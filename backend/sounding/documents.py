"""Datatracker snapshots -> ``documents`` and ``events`` (specs/ext-datatracker.md, R5-R8). Shared layer.

* A document seen for the first time only gets its row: no event (decision 7 (a)), so starting to
  track a WG does not fill "Procedural updates" with every document.
* For a known document, a higher revision makes ``ietf.id_action`` and every changed state of a type
  ``makes_events`` accepts makes one event of the kind below (one per kind and comparison). ``item_id`` / ``conversation_id`` stay NULL.
* ``events.dedupe_key`` (unique) keeps a second source that reports the same document, or the same
  fetch run twice, from adding a second event; inserts use ON CONFLICT DO NOTHING.
* A document missing from a snapshot is left as it is (the snapshot may be cut at the per-source cap).

The caller commits: the snapshot is applied in the same transaction as the source's ``job_runs``
row, and nothing is written when the fetch failed (R11).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from sounding.classify import STATE_CHANGE
from sounding.models import Document, Event, Source
from sounding.sources.datatracker import DocumentSnapshot, document_url

ORIGIN = "datatracker"

# (state type, slug) -> event kind; anything else that changes is ietf.state_change (R6).
_KIND_BY_STATE: dict[tuple[str, str], str] = {
    ("draft-stream-ietf", "c-adopt"): "ietf.wg_adoption_call",
    ("draft-stream-ietf", "wg-lc"): "ietf.last_call",
    ("draft-iesg", "lc"): "ietf.last_call",
    ("draft-iesg", "approved"): "ietf.publication",
    ("draft-iesg", "ann"): "ietf.publication",
    ("draft-iesg", "pub"): "ietf.publication",
    ("draft", "rfc"): "ietf.publication",
}
# When one comparison changes several state types into the same (non-state_change) kind, only the first type
# here makes an event.
_TYPE_ORDER = ("draft", "draft-iesg", "draft-stream-ietf", "draft-rfceditor")


def kind_for(state_type: str, slug: str) -> str:
    return _KIND_BY_STATE.get((state_type, slug), STATE_CHANGE)


def makes_events(state_type: str) -> bool:
    """Only the document, stream, IESG and RFC Editor states make events (R22). The others (IANA review,
    IANA action, expert review, ...) are kept in ``documents`` but change too often to be procedural news."""
    return state_type in ("draft", "draft-iesg", "draft-rfceditor") or state_type.startswith("draft-stream-")


@dataclass
class ApplyCounts:
    documents: int = 0
    new_documents: int = 0
    changed: int = 0
    events: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"documents": self.documents, "new_documents": self.new_documents, "changed": self.changed, "events": self.events}


def _rev_number(rev: str | None) -> int | None:
    return int(rev) if rev and rev.isdigit() else None


def _versioned(name: str, rev: str | None) -> str:
    return f"{name}-{rev}" if rev else name


def _when(snap: DocumentSnapshot, now: datetime) -> datetime:
    return snap.dt_updated_at if snap.dt_updated_at is not None and snap.dt_updated_at <= now else now


def _add_event(session: Session, source: Source, *, kind: str, ref: str, occurred_at: datetime, data: dict[str, Any], key: str) -> int:
    result = session.execute(
        insert(Event)
        .values(source_id=source.id, item_id=None, conversation_id=None, kind=kind, ref=ref,
                occurred_at=occurred_at, data=data, dedupe_key=key)
        .on_conflict_do_nothing(index_elements=[Event.dedupe_key])
        .returning(Event.id)
    )
    return 1 if result.scalar_one_or_none() is not None else 0


def _diff_events(
    session: Session, source: Source, old: Document, snap: DocumentSnapshot, base: str, now: datetime
) -> int:
    url = document_url(base, snap.name)
    group = snap.group_acronym or old.group_acronym
    occurred = _when(snap, now)
    stamp = snap.dt_updated_at.isoformat() if snap.dt_updated_at else now.isoformat()
    ref = _versioned(snap.name, snap.rev)
    made = 0
    new_rev, old_rev = _rev_number(snap.rev), _rev_number(old.rev)
    if new_rev is not None and old_rev is not None and new_rev > old_rev:
        made += _add_event(
            session, source, kind="ietf.id_action", ref=ref, occurred_at=occurred, key=f"dt:{snap.name}:rev:{snap.rev}",
            data={"origin": ORIGIN, "name": snap.name, "group": group, "state_type": "rev",
                  "from": {"slug": old.rev, "name": old.rev}, "to": {"slug": snap.rev, "name": snap.rev}, "url": url},
        )
    old_states: dict[str, Any] = old.states or {}
    seen_kinds: set[str] = set()
    order = {t: i for i, t in enumerate(_TYPE_ORDER)}
    for stype in sorted(snap.states, key=lambda t: (order.get(t, len(order)), t)):
        if not makes_events(stype):
            continue
        after = snap.states[stype]
        before = old_states.get(stype)
        if isinstance(before, dict) and before.get("slug") == after["slug"]:
            continue
        kind = kind_for(stype, after["slug"])
        if kind in seen_kinds:
            continue  # e.g. IESG "approved" and the document becoming an RFC: one publication event
        if kind != STATE_CHANGE:
            seen_kinds.add(kind)
        made += _add_event(
            session, source, kind=kind, ref=ref, occurred_at=occurred,
            key=f"dt:{snap.name}:{stype}:{after['slug']}:{stamp}",
            data={"origin": ORIGIN, "name": snap.name, "group": group, "state_type": stype,
                  "from": {"slug": before.get("slug"), "name": before.get("name")} if isinstance(before, dict) else None,
                  "to": dict(after), "url": url},
        )
    return made


def apply_snapshot(
    session: Session, source: Source, snapshots: list[DocumentSnapshot], *, base: str, now: datetime
) -> ApplyCounts:
    """Upsert ``documents`` from one source's snapshot and add the events for what changed. Does not commit."""
    counts = ApplyCounts(documents=len(snapshots))
    if not snapshots:
        return counts
    names = [s.name for s in snapshots]
    existing = {d.name: d for d in session.scalars(select(Document).where(Document.name.in_(names)).with_for_update())}
    for snap in snapshots:
        old = existing.get(snap.name)
        if old is None:
            doc = Document(
                name=snap.name, rev=snap.rev, title=snap.title, group_acronym=snap.group_acronym, stream=snap.stream,
                states=snap.states, rfc_number=snap.rfc_number, replaced_by=snap.replaced_by,
                dt_updated_at=snap.dt_updated_at, first_seen_at=now, last_seen_at=now, updated_at=now,
            )
            session.add(doc)
            existing[snap.name] = doc
            counts.new_documents += 1
            continue
        changed = (
            old.rev != snap.rev or (old.states or {}) != snap.states or old.title != snap.title
            or old.stream != snap.stream or old.rfc_number != snap.rfc_number
            or (snap.group_acronym is not None and old.group_acronym != snap.group_acronym)
        )
        if changed:
            counts.events += _diff_events(session, source, old, snap, base, now)
            counts.changed += 1
            old.rev, old.title, old.stream, old.states = snap.rev, snap.title, snap.stream, snap.states
            old.rfc_number = snap.rfc_number
            if snap.group_acronym is not None:  # a prefix source does not know the group: keep it
                old.group_acronym = snap.group_acronym
            if snap.replaced_by is not None:
                old.replaced_by = snap.replaced_by
            old.updated_at = now
        if snap.dt_updated_at is not None:
            old.dt_updated_at = snap.dt_updated_at
        old.last_seen_at = now
    session.flush()
    return counts
