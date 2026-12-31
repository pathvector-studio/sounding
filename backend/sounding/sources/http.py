"""The HTTP fetch shared by the RSS and Datatracker adapters.

User-Agent ``Sounding/<VERSION> (+<repo>; <FETCH_CONTACT>)``, the EXTERNAL_TIMEOUT_SECONDS timeout,
redirects followed by hand (at most 5, http/https only, every hop checked) and the body streamed and
capped. FETCH_CONTACT goes into the User-Agent only; errors carry fixed tokens, never server output
or the URL.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from sounding.config import Settings
from sounding.sources.base import SourceError

MAX_REDIRECTS = 5
MAX_BODY_BYTES = 5 * 1024 * 1024
REPO_URL = "https://github.com/pathvector-studio/sounding"
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def app_version() -> str:
    """``SOUNDING_VERSION`` if set, else the ``VERSION`` file next to the package or at the repo
    root (the Docker image copies only ``backend/``, so there it is "dev" unless the file or the
    variable is provided), else "dev"."""
    env = os.environ.get("SOUNDING_VERSION", "").strip()
    if env:
        return env
    here = Path(__file__).resolve()
    for base in (here.parents[2], here.parents[3]):  # <app>/VERSION, <repo>/VERSION
        try:
            text = (base / "VERSION").read_text(encoding="utf-8").strip()
        except (OSError, IndexError, UnicodeDecodeError):
            continue
        if text and len(text) <= 40 and text.isprintable():
            return text
    return "dev"


def user_agent(settings: Settings) -> str:
    contact = settings.fetch_contact.get_secret_value().strip() if settings.fetch_contact_is_set else ""
    parts = f"+{REPO_URL}; {contact}" if contact else f"+{REPO_URL}"
    return f"Sounding/{app_version()} ({parts})"


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise SourceError("unsupported_url")


def make_client(settings: Settings, *, accept: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        transport=transport,
        timeout=float(settings.external_timeout_seconds),
        follow_redirects=False,
        headers={"User-Agent": user_agent(settings), "Accept": accept},
    )


class HttpStatusError(SourceError):
    """A non-2xx, non-304 final response. ``retry_after`` is the raw Retry-After header, if any."""

    def __init__(self, status: int, retry_after: str | None = None):
        super().__init__(f"http_{status}")
        self.status = status
        self.retry_after = retry_after


def get(
    client: httpx.Client, url: str, headers: dict[str, str] | None = None, *, max_bytes: int = MAX_BODY_BYTES
) -> tuple[httpx.Response, bytes]:
    """GET following up to MAX_REDIRECTS redirects; returns (response, body). 304 returns an empty body."""
    for hop in range(MAX_REDIRECTS + 1):
        check_url(url)
        try:
            with client.stream("GET", url, headers=headers or {}) as resp:
                if resp.status_code in REDIRECT_STATUSES:
                    location = resp.headers.get("location")
                    if not location:
                        raise HttpStatusError(resp.status_code)
                    if hop == MAX_REDIRECTS:
                        raise SourceError("too_many_redirects")
                    url = urljoin(url, location)
                    continue
                if resp.status_code == 304:
                    return resp, b""
                if not 200 <= resp.status_code < 300:
                    raise HttpStatusError(resp.status_code, resp.headers.get("retry-after"))
                declared = resp.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    raise SourceError("response_too_large")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise SourceError("response_too_large")
                return resp, bytes(buf)
        except SourceError:
            raise
        except httpx.TimeoutException:
            raise SourceError("timeout") from None
        except httpx.InvalidURL:
            raise SourceError("unsupported_url") from None
        except httpx.HTTPError:
            raise SourceError("connection_error") from None
    raise SourceError("too_many_redirects")  # unreachable; keeps the type checker calm
