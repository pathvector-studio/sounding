"""IETF Datatracker over its read-only JSON API (specs/ext-datatracker.md, stage 1).

One source per unit of tracking: ``group:<wg>`` (the drafts of a working group) or
``prefix:<draft prefix>`` (drafts whose name starts with it). One fetch returns the *current state*
of those documents; ``sounding.documents`` turns the difference with the previous snapshot into
events. Nothing about people is requested or kept: only name, revision, title, group, stream,
states, RFC number and the last-modified time (R2, R15).

Requests (shape checked against the real API in the spec's stage 0, 2026-12-31):

* the state table ``/api/v1/doc/state/?format=json&limit=1000`` once per adapter (one per fetch run);
* per source ``/api/v1/doc/document/?format=json&type=draft&limit=N`` plus
  ``group__acronym=<wg>`` or ``name__startswith=<prefix>``, following ``meta.next`` up to
  DATATRACKER_MAX_PAGES pages and DATATRACKER_MAX_DOCS_PER_SOURCE documents. The API refuses
  ``order_by=time`` (400), so the order is the server's and a cut is not by recency.

The draft resource carries ``rfc_number`` but it is null for published drafts (the RFC is a
separate document since 2023), so ``rfc_number`` is normally None; publication shows as the
``draft`` state ``rfc`` / IESG state ``pub``.

HTTP behaviour (User-Agent with FETCH_CONTACT, timeout, redirect and size caps) is ``sources.http``.
An unexpected response shape fails with ``unexpected_response`` and nothing is guessed (R13).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

from sounding.config import Settings
from sounding.models import Source
from sounding.sources import http
from sounding.sources.base import SourceError, SourceSkipped

log = logging.getLogger(__name__)

KIND = "datatracker"
ACCEPT = "application/json"
PAGE_SIZE = 100
STATE_TABLE_LIMIT = 1000
_PREFIX_RE = re.compile(r"^draft-[a-z0-9-]+$")
_DOC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.+_-]{0,199}$")


def group_key(wg: str) -> str:
    return f"group:{wg}"


def prefix_key(prefix: str) -> str:
    return f"prefix:{prefix}"


def normalize_prefix(value: str) -> str:
    return value.strip().lower()


def prefix_is_specific(prefix: str) -> bool:
    """R3: ``draft-`` and at least two further non-empty parts (``draft-ietf-sidrops-``, ``draft-example-foo``).

    ``draft-``, ``draft-ietf-`` and anything that is not a plain draft name prefix are too broad to fetch."""
    prefix = normalize_prefix(prefix)
    if not _PREFIX_RE.match(prefix):
        return False
    return len([p for p in prefix[len("draft-"):].split("-") if p]) >= 2


def source_url(base: str, key: str) -> str | None:
    """The human page for a source (``sources.url``)."""
    base = base.rstrip("/")
    kind, _, value = key.partition(":")
    if kind == "group":
        return f"{base}/group/{value}/documents/"
    if kind == "prefix":
        return f"{base}/doc/search?" + urlencode({"name": value, "sort": "", "rfcs": "on", "activedrafts": "on"})
    return None


def document_url(base: str, name: str) -> str:
    return f"{base.rstrip('/')}/doc/{name}/"


@dataclass(frozen=True)
class DocumentSnapshot:
    name: str  # without the revision
    rev: str | None
    title: str
    group_acronym: str | None  # known for group sources; None from a prefix source
    stream: str | None
    states: dict[str, dict[str, str]]  # state type -> {"slug", "name"}
    rfc_number: int | None
    replaced_by: str | None
    dt_updated_at: datetime | None


@dataclass(frozen=True)
class Snapshot:
    documents: list[DocumentSnapshot]
    truncated: int = 0  # documents beyond DATATRACKER_MAX_DOCS_PER_SOURCE (from meta.total_count)
    requests: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)


def _last_segment(uri: Any) -> str | None:
    if not isinstance(uri, str) or not uri.strip("/"):
        return None
    return uri.rstrip("/").rsplit("/", 1)[-1] or None


def _parse_time(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SourceError("unexpected_response")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SourceError("unexpected_response") from None
    # The API sends UTC with "Z" (stage 0); a naive time is still taken as UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class DatatrackerAdapter:
    kind: ClassVar[str] = KIND

    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._settings = settings
        self._base = settings.ietf_datatracker_base.strip().rstrip("/")
        self._clock = clock
        self._client = http.make_client(settings, accept=ACCEPT, transport=transport)
        self._states: dict[str, tuple[str, str, str]] | None = None  # resource path -> (type, slug, name)
        self.requests = 0

    def close(self) -> None:
        self._client.close()

    # --- HTTP -------------------------------------------------------------------------------------

    def _get_json(self, url: str) -> dict[str, Any]:
        self.requests += 1
        _resp, body = http.get(self._client, url)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise SourceError("unexpected_response") from None
        if not isinstance(data, dict):
            raise SourceError("unexpected_response")
        return data

    def _next_url(self, data: dict[str, Any]) -> str | None:
        meta = data.get("meta")
        if not isinstance(meta, dict):
            raise SourceError("unexpected_response")
        nxt = meta.get("next")
        if nxt is None:
            return None
        if not isinstance(nxt, str):
            raise SourceError("unexpected_response")
        url = urljoin(self._base + "/", nxt)
        if urlsplit(url).netloc != urlsplit(self._base).netloc:
            raise SourceError("unexpected_response")  # never follow paging to another host
        return url

    def _pages(self, first_url: str, max_pages: int):
        """Yield (page_data, objects) following meta.next; raise too_many_pages past ``max_pages``."""
        url: str | None = first_url
        pages = 0
        while url is not None:
            if pages >= max_pages:
                raise SourceError("too_many_pages")
            data = self._get_json(url)
            pages += 1
            objects = data.get("objects")
            if not isinstance(objects, list):
                raise SourceError("unexpected_response")
            yield data, objects
            url = self._next_url(data)

    # --- state table ------------------------------------------------------------------------------

    def _state_table(self) -> dict[str, tuple[str, str, str]]:
        if self._states is not None:
            return self._states
        table: dict[str, tuple[str, str, str]] = {}
        url = f"{self._base}/api/v1/doc/state/?" + urlencode({"format": "json", "limit": STATE_TABLE_LIMIT})
        for _data, objects in self._pages(url, max(1, self._settings.datatracker_max_pages)):
            for obj in objects:
                if not isinstance(obj, dict):
                    raise SourceError("unexpected_response")
                uri, slug, stype = obj.get("resource_uri"), obj.get("slug"), _last_segment(obj.get("type"))
                if not isinstance(uri, str) or not isinstance(slug, str) or not slug or not stype:
                    raise SourceError("unexpected_response")
                name = obj.get("name")
                # An unnamed state keeps its slug as the label (R13).
                table[urlsplit(uri).path] = (stype, slug, name if isinstance(name, str) and name.strip() else slug)
        self._states = table
        return table

    # --- documents --------------------------------------------------------------------------------

    def _parse_document(self, obj: Any, table: dict[str, tuple[str, str, str]], group: str | None) -> tuple[DocumentSnapshot, int]:
        if not isinstance(obj, dict):
            raise SourceError("unexpected_response")
        name, title, rev, states = obj.get("name"), obj.get("title"), obj.get("rev"), obj.get("states")
        if not isinstance(name, str) or not _DOC_NAME_RE.match(name):
            raise SourceError("unexpected_response")
        if not isinstance(title, str) or not isinstance(states, list):
            raise SourceError("unexpected_response")
        if rev is not None and not isinstance(rev, str):
            raise SourceError("unexpected_response")
        parsed: dict[str, dict[str, str]] = {}
        unknown = 0
        for uri in states:
            if not isinstance(uri, str):
                raise SourceError("unexpected_response")
            entry = table.get(urlsplit(uri).path)
            if entry is None:
                unknown += 1  # a state added after the table was read: left out, counted
                continue
            stype, slug, label = entry
            parsed[stype] = {"slug": slug, "name": label}
        rfc = obj.get("rfc_number")
        if isinstance(rfc, str) and rfc.isdigit():
            rfc = int(rfc)
        if rfc is not None and not isinstance(rfc, int):
            raise SourceError("unexpected_response")
        return DocumentSnapshot(
            name=name,
            rev=rev.strip() if isinstance(rev, str) and rev.strip() else None,
            title=" ".join(title.split()) or name,
            group_acronym=group,
            stream=_last_segment(obj.get("stream")),
            states=parsed,
            rfc_number=rfc,
            replaced_by=None,  # not part of the document resource (related documents; confirmed in stage 0)
            dt_updated_at=_parse_time(obj.get("time")),
        ), unknown

    def fetch_snapshot(self, source: Source) -> Snapshot:
        kind, _, value = source.key.partition(":")
        if kind == "group" and value:
            query = {"group__acronym": value}
            group: str | None = value
        elif kind == "prefix" and value:
            if not prefix_is_specific(value):
                raise SourceSkipped("prefix_too_broad")
            query = {"name__startswith": normalize_prefix(value)}
            group = None
        else:
            raise SourceError("unsupported_key")
        before = self.requests
        table = self._state_table()
        max_docs = max(1, self._settings.datatracker_max_docs_per_source)
        params = {"format": "json", "type": "draft", "limit": min(PAGE_SIZE, max_docs), **query}
        url = f"{self._base}/api/v1/doc/document/?" + urlencode(params)
        docs: dict[str, DocumentSnapshot] = {}
        total: int | None = None
        unknown = 0
        for data, objects in self._pages(url, max(1, self._settings.datatracker_max_pages)):
            count = data["meta"].get("total_count")
            if isinstance(count, int):
                total = count
            for obj in objects:
                doc, n = self._parse_document(obj, table, group)
                unknown += n
                docs.setdefault(doc.name, doc)
            if len(docs) >= max_docs:
                break
        kept = list(docs.values())[:max_docs]
        truncated = max(0, (total if total is not None else len(docs)) - len(kept))
        notes = (f"unknown_states:{unknown}",) if unknown else ()
        return Snapshot(kept, truncated, self.requests - before, notes)


def retry_after_until(value: str | None, now: datetime) -> datetime | None:
    """Parse a Retry-After header (seconds or an HTTP date); None when absent, unreadable or past. Capped at 7 days."""
    if not value or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        until: datetime | None = now + timedelta(seconds=min(int(value), 7 * 86400))
    else:
        try:
            until = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if until is None:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        until = min(until, now + timedelta(days=7))
    return until if until > now else None
