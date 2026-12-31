"""Where a conversation's drafts stand in the IETF process (specs/ext-datatracker.md, stage 2, R17-R21).

Read-only: nothing here writes. A conversation is linked to Datatracker ``documents`` by query, never by a
stored column (a conversation can touch several drafts, a draft has several conversations, and merging
conversations would break a stored link):

* draft names in the conversation's subject, then the ``ref`` of the conversation's own events (auto mails
  such as "I-D Action: draft-...-04"), in that order, without the revision;
* only names that have a ``documents`` row; at most ``MAX_LINKED_DOCUMENTS``.

``process_views`` gives, per conversation, one dict per linked document::

    {"doc": "draft-x-04", "name": "draft-x", "state": "In WG Last Call", "state_type": "draft-stream-ietf",
     "since": "2026-10-01" | None, "url": "<IETF_DATATRACKER_BASE>/doc/draft-x/" | None}

``state`` is one headline state chosen by ``headline`` (the furthest stage that is set); ``since`` is the day
of the Datatracker event that set it, when Sounding saw it change (a state already set at the first fetch
has none). The values are fetched ones only: no LLM writes them (docs/DESIGN.md 3.2).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sounding.models import Conversation, Document, Event
from sounding.sources.datatracker import document_url

MAX_LINKED_DOCUMENTS = 3
MILESTONE_KINDS = frozenset({"ietf.wg_adoption_call", "ietf.last_call", "ietf.publication"})

_DRAFT_RE = re.compile(r"(?<![\w-])draft-[a-z0-9]+(?:-[a-z0-9]+)+", re.IGNORECASE)
_REV_RE = re.compile(r"-\d{2}$")
# The document state wins when it ends the draft's life; otherwise the IESG / RFC Editor / stream states.
_FINAL_DRAFT_SLUGS = frozenset({"rfc", "repl", "expired", "auth-rm", "ietf-rm"})
_IESG_IDLE = "idexists"  # "I-D Exists": not in front of the IESG, so the stream state says more


def base_name(name: str) -> str:
    """``draft-x-04`` -> ``draft-x`` (lower case)."""
    return _REV_RE.sub("", name.strip().lower())


def draft_names(text: str | None) -> list[str]:
    """Draft names in ``text``, without revision, in order of appearance, no duplicates."""
    return list(dict.fromkeys(base_name(m) for m in _DRAFT_RE.findall(text or "")))


def headline(states: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """``(state type, {"slug", "name"})`` that says best where the draft is, or None without states."""
    states = {k: v for k, v in (states or {}).items() if isinstance(v, dict) and v.get("slug")}
    draft = states.get("draft")
    if draft and draft["slug"] in _FINAL_DRAFT_SLUGS:
        return "draft", draft
    if "draft-rfceditor" in states:
        return "draft-rfceditor", states["draft-rfceditor"]
    iesg = states.get("draft-iesg")
    if iesg and iesg["slug"] != _IESG_IDLE:
        return "draft-iesg", iesg
    stream = sorted(t for t in states if t.startswith("draft-stream-"))
    if stream:
        return stream[0], states[stream[0]]
    if draft:
        return "draft", draft
    return None


def linked_documents(session: Session, conversation_ids: list[int]) -> dict[int, list[str]]:
    """conversation id -> names of its documents (subject first, then its events), only those in ``documents``."""
    if not conversation_ids:
        return {}
    candidates: dict[int, list[str]] = {}
    for cid, subject in session.execute(
        select(Conversation.id, Conversation.subject).where(Conversation.id.in_(conversation_ids))
    ):
        candidates[cid] = draft_names(subject)
    for cid, ref in session.execute(
        select(Event.conversation_id, Event.ref)
        .where(Event.conversation_id.in_(conversation_ids), Event.ref.is_not(None))
        .order_by(Event.occurred_at, Event.id)
    ):
        names = candidates.setdefault(cid, [])
        for n in draft_names(ref):
            if n not in names:
                names.append(n)
    wanted = {n for names in candidates.values() for n in names}
    if not wanted:
        return {}
    known = set(session.scalars(select(Document.name).where(Document.name.in_(wanted))))
    out: dict[int, list[str]] = {}
    for cid, names in candidates.items():
        kept = [n for n in names if n in known][:MAX_LINKED_DOCUMENTS]
        if kept:
            out[cid] = kept
    return out


def _since(session: Session, docs: dict[str, tuple[str, dict[str, Any]]]) -> dict[str, datetime]:
    """name -> when Sounding last saw its headline state set (a Datatracker event), if it did."""
    if not docs:
        return {}
    out: dict[str, datetime] = {}
    for ev in session.scalars(
        select(Event)
        .where(Event.item_id.is_(None), Event.data["origin"].astext == "datatracker",
               Event.data["name"].astext.in_(list(docs)))
        .order_by(Event.occurred_at, Event.id)
    ):
        data = ev.data or {}
        stype, cur = docs.get(str(data.get("name")), (None, {}))
        if data.get("state_type") == stype and (data.get("to") or {}).get("slug") == cur.get("slug"):
            out[data["name"]] = ev.occurred_at  # ascending: the last one wins
    return out


def document_views(session: Session, names: list[str], *, base: str | None) -> dict[str, dict[str, Any]]:
    """name -> the view described in the module docstring, for the names that have a ``documents`` row."""
    if not names:
        return {}
    rows = {d.name: d for d in session.scalars(select(Document).where(Document.name.in_(names)))}
    heads = {n: h for n, d in rows.items() if (h := headline(d.states)) is not None}
    since = _since(session, heads)
    out: dict[str, dict[str, Any]] = {}
    for name, d in rows.items():
        stype, st = heads.get(name, (None, {}))
        when = since.get(name)
        out[name] = {
            "doc": f"{name}-{d.rev}" if d.rev else name, "name": name,
            "state": (st.get("name") or st.get("slug")) if st else None, "state_type": stype,
            "since": when.astimezone(UTC).date().isoformat() if when else None,
            "url": document_url(base, name) if base else None,
        }
    return out


def process_views(session: Session, conversation_ids: list[int], *, base: str | None) -> dict[int, list[dict[str, Any]]]:
    """conversation id -> views of its linked documents, in link order (see the module docstring)."""
    links = linked_documents(session, conversation_ids)
    views = document_views(session, sorted({n for ns in links.values() for n in ns}), base=base)
    return {cid: [views[n] for n in names if n in views] for cid, names in links.items()}


def stored_process_state(session: Session, conversation_id: int) -> dict[str, Any] | None:
    """What a new state version keeps as ``process_state``: the first linked document, docs/DESIGN.md 3.2 shape."""
    views = process_views(session, [conversation_id], base=None).get(conversation_id) or []
    if not views or views[0]["state"] is None:
        return None
    v = views[0]
    return {"doc": v["doc"], "state": v["state"], "state_type": v["state_type"], "since": v["since"]}


def process_changes(
    session: Session, conversation_ids: list[int], start: datetime, end: datetime
) -> dict[int, tuple[int, int]]:
    """conversation id -> (Datatracker events in ``[start, end)`` about its documents, of which milestones)."""
    links = linked_documents(session, conversation_ids)
    names = {n for ns in links.values() for n in ns}
    if not names:
        return {}
    per_doc: dict[str, list[str]] = {}
    for ev in session.scalars(
        select(Event).where(
            Event.item_id.is_(None), Event.data["origin"].astext == "datatracker",
            Event.data["name"].astext.in_(sorted(names)), Event.occurred_at >= start, Event.occurred_at < end,
        )
    ):
        per_doc.setdefault(str((ev.data or {}).get("name")), []).append(ev.kind)
    out: dict[int, tuple[int, int]] = {}
    for cid, ns in links.items():
        kinds = [k for n in ns for k in per_doc.get(n, [])]
        if kinds:
            out[cid] = (len(kinds), sum(1 for k in kinds if k in MILESTONE_KINDS))
    return out
