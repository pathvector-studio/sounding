"""ext-datatracker stage 2 (R17-R22): conversations linked to Datatracker documents, their process state in
the digest, the Web UI and ``state_json.process_state``, and the selection score. Real Postgres, no network:
the documents and Datatracker events are written directly (stage 1's fetch is covered in test_datatracker)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sounding import conversations as conv
from sounding import process as pr
from sounding import select as sel
from sounding import state as st
from sounding.config import Settings
from sounding.db import get_session_factory
from sounding.deliver import build_webhook_message, render_digest_html
from sounding.digest import build_digest, render_digest_text
from sounding.documents import apply_snapshot, makes_events
from sounding.llm import FakeProvider, LLMClient
from sounding.models import ConversationState, Digest, Document, Event, Item, Source
from sounding.profile import Profile
from sounding.sources.datatracker import DocumentSnapshot
from sounding.web.app import create_app

BASE = "https://datatracker.example.org"
WEB = "https://digest.example.com"
WG = "example-wg"
FOO = "draft-ietf-example-wg-foo"
BAR = "draft-ietf-example-wg-bar"
BAZ = "draft-example-baz"
T0 = datetime(2026, 10, 1, 12, tzinfo=UTC)
NOW = datetime(2026, 10, 2, 3, 0, tzinfo=UTC)  # digest at 07:00 Asia/Tokyo -> period ends 2026-10-01T22:00Z
SECRET = "unit-test-session-secret-" + "k" * 24
_n = 0

WG_DOC = {"draft": {"slug": "active", "name": "Active"}, "draft-stream-ietf": {"slug": "wg-doc", "name": "WG Document"},
          "draft-iesg": {"slug": "idexists", "name": "I-D Exists"}}
WG_LC = {**WG_DOC, "draft-stream-ietf": {"slug": "wg-lc", "name": "In WG Last Call"}}


def make_settings(**kw) -> Settings:
    base = dict(
        database_url="postgresql+psycopg://u:p@localhost:1/none", fetch_contact="contact@example.net",
        identity_secret="unit-test-identity-secret-0123456789", profile_path="/nonexistent/profile.yaml",
        ietf_datatracker_base=BASE, tz="Asia/Tokyo", public_base_url=WEB, llm_provider="none",
    )
    base.update(kw)
    return Settings(_env_file=None, **base)


def prof() -> Profile:
    return Profile.model_validate({"ietf": {"working_groups": [WG], "drafts": ["draft-ietf-example-wg-"]},
                                   "profile": {"language": "en"}})


@pytest.fixture
def sf(session):
    return get_session_factory()


@pytest.fixture
def srcs(session):
    ml = Source(kind="ietf_mail", key=WG)
    dt = Source(kind="datatracker", key=f"group:{WG}")
    session.add_all([ml, dt])
    session.commit()
    return ml, dt


def msg(session, src, subject, *, hours=0.0, auto=False, irt=None, mid=None, author="Alice Example"):
    global _n
    _n += 1
    it = Item(
        source_id=src.id, external_id=f"ext-{_n}", title=subject, published_at=T0 + timedelta(hours=hours),
        message_id=mid or f"<p{_n}@example.com>", in_reply_to=irt, author_name=author, author_key=author,
        body_text="I support this.", is_auto=auto, url=f"https://mailarchive.example.com/{_n}",
    )
    session.add(it)
    session.flush()
    conv.assign(session, it)
    session.commit()
    return it


def document(session, name, states, rev="03"):
    session.add(Document(name=name, rev=rev, title=f"Title of {name}", group_acronym=WG, stream="ietf", states=states))
    session.commit()


def dt_event(session, dt, name, kind, stype, before, after, *, at, rev="04"):
    session.add(Event(
        source_id=dt.id, kind=kind, ref=f"{name}-{rev}", occurred_at=at, dedupe_key=f"dt:{name}:{stype}:{after['slug']}:{at.isoformat()}",
        data={"origin": "datatracker", "name": name, "group": WG, "state_type": stype, "from": before, "to": after,
              "url": f"{BASE}/doc/{name}/"},
    ))
    session.commit()


# --- pure helpers -------------------------------------------------------------------------------------

def test_draft_names_and_headline():
    assert pr.draft_names("WGLC: Draft-IETF-Example-WG-Foo-03 and draft-example-baz (re draft-ietf-example-wg-foo)") == [FOO, BAZ]
    assert pr.draft_names("re-draft-x-y is not a name; nor is draft-") == []
    assert pr.base_name("draft-x-y-12") == "draft-x-y" and pr.base_name("draft-x-y") == "draft-x-y"
    assert pr.headline(WG_LC) == ("draft-stream-ietf", {"slug": "wg-lc", "name": "In WG Last Call"})
    iesg = {**WG_DOC, "draft-iesg": {"slug": "lc", "name": "In Last Call"}}
    assert pr.headline(iesg)[1]["name"] == "In Last Call"  # in front of the IESG: that says more
    queue = {**iesg, "draft-rfceditor": {"slug": "auth48", "name": "AUTH48"}}
    assert pr.headline(queue)[0] == "draft-rfceditor"
    rfc = {**queue, "draft": {"slug": "rfc", "name": "RFC"}}
    assert pr.headline(rfc) == ("draft", {"slug": "rfc", "name": "RFC"})
    assert pr.headline({"draft": {"slug": "active", "name": "Active"}})[1]["name"] == "Active"
    assert pr.headline({}) is None and pr.headline(None) is None


def test_only_procedural_state_types_make_events(session, srcs):
    _ml, dt = srcs
    assert makes_events("draft") and makes_events("draft-stream-ietf") and makes_events("draft-stream-irtf")
    assert makes_events("draft-iesg") and makes_events("draft-rfceditor")
    assert not makes_events("draft-iana-review") and not makes_events("draft-iana-action")

    def snap(states):
        return DocumentSnapshot(name=FOO, rev="03", title="t", group_acronym=WG, stream="ietf", states=states,
                                rfc_number=None, replaced_by=None, dt_updated_at=T0)

    iana = {"draft-iana-review": {"slug": "need-rev", "name": "IANA - Review Needed"}}
    apply_snapshot(session, dt, [snap({**WG_DOC, **iana})], base=BASE, now=T0)
    session.commit()
    iana2 = {"draft-iana-review": {"slug": "ok-act", "name": "IANA OK - Actions Needed"}}
    counts = apply_snapshot(session, dt, [snap({**WG_LC, **iana2})], base=BASE, now=T0 + timedelta(hours=1))
    session.commit()
    assert counts.events == 1  # the WG state only; the IANA change is stored but makes no event
    assert [e.data["state_type"] for e in session.scalars(select(Event))] == ["draft-stream-ietf"]
    assert session.scalar(select(Document.states).where(Document.name == FOO))["draft-iana-review"]["slug"] == "ok-act"


# --- linking and views --------------------------------------------------------------------------------

def test_linked_documents_from_subject_then_events(session, srcs):
    ml, dt = srcs
    for n in (FOO, BAR, BAZ, "draft-ietf-example-wg-four"):
        document(session, n, WG_DOC)
    a = msg(session, ml, f"[{WG}] WGLC: {FOO}-03 and draft-unknown-thing", mid="<a@example.com>")
    msg(session, ml, f"I-D Action: {BAR}-01.txt", auto=True, hours=1, irt="<a@example.com>")
    # the conversation's own (mail) event refs link too, with the revision stripped
    session.add(Event(source_id=ml.id, item_id=None, conversation_id=a.conversation_id, kind="ietf.id_action",
                      ref=f"{BAR}-01", occurred_at=T0 + timedelta(hours=1)))
    session.add(Event(source_id=ml.id, conversation_id=a.conversation_id, kind="ietf.other_notice",
                      ref=f"{BAZ}-00", occurred_at=T0 + timedelta(hours=2)))
    session.add(Event(source_id=ml.id, conversation_id=a.conversation_id, kind="ietf.other_notice",
                      ref="draft-ietf-example-wg-four-00", occurred_at=T0 + timedelta(hours=3)))
    other = msg(session, ml, f"[{WG}] lunch", hours=2)
    session.commit()
    links = pr.linked_documents(session, [a.conversation_id, other.conversation_id])
    assert links == {a.conversation_id: [FOO, BAR, BAZ]}  # unknown drafts dropped, at most three
    assert pr.linked_documents(session, []) == {}


def test_views_carry_the_headline_and_since(session, srcs):
    ml, dt = srcs
    document(session, FOO, WG_LC, rev="04")
    document(session, BAR, WG_DOC)
    a = msg(session, ml, f"[{WG}] {FOO} and {BAR}")
    when = T0 + timedelta(hours=3)
    dt_event(session, dt, FOO, "ietf.last_call", "draft-stream-ietf", WG_DOC["draft-stream-ietf"], WG_LC["draft-stream-ietf"], at=when)
    views = pr.process_views(session, [a.conversation_id], base=BASE)[a.conversation_id]
    assert views == [
        {"doc": f"{FOO}-04", "name": FOO, "state": "In WG Last Call", "state_type": "draft-stream-ietf",
         "since": "2026-10-01", "url": f"{BASE}/doc/{FOO}/"},
        {"doc": f"{BAR}-03", "name": BAR, "state": "WG Document", "state_type": "draft-stream-ietf",
         "since": None, "url": f"{BASE}/doc/{BAR}/"},  # set before the first fetch: no since
    ]
    assert pr.stored_process_state(session, a.conversation_id) == {
        "doc": f"{FOO}-04", "state": "In WG Last Call", "state_type": "draft-stream-ietf", "since": "2026-10-01"}


# --- process_state at generation ----------------------------------------------------------------------

def _echo(req):
    import re

    refs = re.findall(r'<message ref="(m\d+)"', req.user)
    return {
        "status_line": "WGLC in progress", "issues": [], "agreed": [], "open_questions": [], "next": [],
        "changed_since_last": None, "sources_used": refs,
    }


def test_summarize_stores_process_state_without_changing_the_prompt(session, sf, srcs):
    ml, _dt = srcs
    document(session, FOO, WG_LC, rev="04")
    a = msg(session, ml, f"[{WG}] WGLC: {FOO}-04")
    fake = FakeProvider([_echo, _echo, _echo])
    client = LLMClient(fake, sf, tz="Asia/Tokyo", daily_budget_usd=Decimal("0"), default_max_tokens=500)
    out = st.summarize_conversation(sf, client, a.conversation_id, language="en")
    assert out.status == "created"
    session.expire_all()
    row = session.scalars(select(ConversationState)).one()
    assert row.state_json["process_state"] == {"doc": f"{FOO}-04", "state": "In WG Last Call",
                                              "state_type": "draft-stream-ietf", "since": None}
    assert row.prompt_version == st.STATE_PROMPT_VERSION == "state-v1"
    assert "In WG Last Call" not in fake.requests[0].user and "process_state" not in fake.requests[0].user
    assert "[In WG Last Call]" in st.render_state(row)
    # an update: the previous state's process_state is not sent back to the model
    msg(session, ml, f"Re: [{WG}] WGLC: {FOO}-04", hours=1, irt=a.message_id, author="Bob Example")
    assert st.summarize_conversation(sf, client, a.conversation_id, language="en").status == "updated"
    assert "In WG Last Call" not in fake.requests[1].user
    # IETF_DATATRACKER=off: no stale value is kept
    msg(session, ml, f"Re: [{WG}] WGLC: {FOO}-04", hours=2, irt=a.message_id, author="Carol Example")
    assert st.summarize_conversation(sf, client, a.conversation_id, language="en", process=False).status == "updated"
    session.expire_all()
    latest = session.scalars(select(ConversationState).order_by(ConversationState.version.desc())).first()
    assert latest.state_json["process_state"] is None


# --- selection ----------------------------------------------------------------------------------------

def test_selection_scores_datatracker_changes_of_linked_drafts(session, sf, srcs):
    ml, dt = srcs
    document(session, FOO, WG_LC, rev="04")
    document(session, BAR, WG_DOC)
    lc = msg(session, ml, f"[{WG}] {FOO} comments", hours=1)
    plain = msg(session, ml, f"[{WG}] {BAR} comments", hours=1)
    dt_event(session, dt, FOO, "ietf.last_call", "draft-stream-ietf", WG_DOC["draft-stream-ietf"], WG_LC["draft-stream-ietf"],
             at=T0 + timedelta(hours=2))
    dt_event(session, dt, FOO, "ietf.id_action", "rev", {"slug": "03", "name": "03"}, {"slug": "04", "name": "04"},
             at=T0 + timedelta(hours=2))
    dt_event(session, dt, BAR, "ietf.state_change", "draft-iesg", None, {"slug": "x", "name": "x"},
             at=T0 - timedelta(days=3))  # before the period: not counted
    d = Digest(period_start=T0 - timedelta(hours=1), period_end=T0 + timedelta(hours=24), language="en", body_json={})
    session.add(d)
    session.commit()
    res = sel.select_for_digest(sf, None, prof(), digest_id=d.id, start=d.period_start, end=d.period_end, now=NOW)
    assert res.conversation_ids[0] == lc.conversation_id
    session.expire_all()
    got = {s.target_id: s for s in session.scalars(select(sel.Selection).where(sel.Selection.digest_id == d.id))}
    comps = got[lc.conversation_id].reasons_json["components"]
    assert (comps["process_changes"], comps["process_milestones"]) == (2, 1)
    assert got[plain.conversation_id].reasons_json["components"]["process_changes"] == 0
    assert got[lc.conversation_id].score - got[plain.conversation_id].score == 2 * sel.W_PROCESS_CHANGES + sel.W_PROCESS_MILESTONES
    assert got[lc.conversation_id].reasons_json["weights"]["process_milestones"] == sel.W_PROCESS_MILESTONES


# --- digest, delivery, Web UI ---------------------------------------------------------------------------

def test_digest_shows_where_the_draft_stands(session, sf, srcs):
    ml, dt = srcs
    document(session, FOO, WG_LC, rev="04")
    a = msg(session, ml, f"[{WG}] WGLC: {FOO}", hours=2)
    dt_event(session, dt, FOO, "ietf.last_call", "draft-stream-ietf", WG_DOC["draft-stream-ietf"], WG_LC["draft-stream-ietf"],
             at=T0 + timedelta(hours=1))
    res = build_digest(sf, make_settings(), client=None, profile=prof(), now=NOW)
    (c,) = [c for c in res.body["conversations"] if c["id"] == a.conversation_id]
    assert c["process"] == [{"doc": f"{FOO}-04", "state": "In WG Last Call", "since": "2026-10-01", "url": f"{BASE}/doc/{FOO}/"}]
    text = render_digest_text(res.body, "en")
    assert f"[In WG Last Call] {FOO}-04 (since 2026-10-01)" in text
    assert f"[In WG Last Call] {FOO}-04 (2026-10-01 から)" in render_digest_text(res.body, "ja")
    assert f'href="{BASE}/doc/{FOO}/"' in render_digest_html(res.body, "en")
    assert "* [In WG Last Call] " in build_webhook_message(make_settings(), res.body, "en", res.digest_id)
    # IETF_DATATRACKER=off: the state is no longer refreshed, so it is not shown
    off = build_digest(sf, make_settings(ietf_datatracker="off"), client=None, profile=prof(), now=NOW)
    assert all(c["process"] == [] for c in off.body["conversations"])


def _moved_documents(session, srcs):
    """FOO: Last Call and a new revision (folded with its I-D Action mail), linked to a conversation; BAR: a later
    plain state change; plus a mail notice about no draft."""
    ml, dt = srcs
    document(session, FOO, WG_LC, rev="04")
    document(session, BAR, {**WG_DOC, "draft-iesg": {"slug": "pub-req", "name": "Publication Requested"}}, rev="07")
    a = msg(session, ml, f"[{WG}] WGLC: {FOO}", hours=2)
    dt_event(session, dt, FOO, "ietf.last_call", "draft-stream-ietf", WG_DOC["draft-stream-ietf"], WG_LC["draft-stream-ietf"],
             at=T0 + timedelta(hours=1))
    dt_event(session, dt, FOO, "ietf.id_action", "rev", {"slug": "03", "name": "03"}, {"slug": "04", "name": "04"},
             at=T0 + timedelta(hours=1, minutes=5))
    dt_event(session, dt, BAR, "ietf.state_change", "draft-iesg", WG_DOC["draft-iesg"],
             {"slug": "pub-req", "name": "Publication Requested"}, at=T0 + timedelta(hours=5), rev="07")
    notice = msg(session, ml, f"I-D Action: {FOO}-04.txt", hours=1, auto=True, author="internet-drafts")
    other = msg(session, ml, "WG meeting schedule", hours=3, auto=True, author="secretariat")
    session.add_all([
        Event(source_id=ml.id, item_id=notice.id, conversation_id=notice.conversation_id, kind="ietf.id_action",
              ref=f"{FOO}-04", occurred_at=notice.published_at),
        Event(source_id=ml.id, item_id=other.id, conversation_id=other.conversation_id, kind="ietf.other_notice",
              ref=None, occurred_at=other.published_at),
    ])
    session.commit()
    return a, notice, other


def test_digest_groups_procedural_updates_by_document(session, sf, srcs):
    a, notice, other = _moved_documents(session, srcs)
    body = build_digest(sf, make_settings(), client=None, profile=prof(), now=NOW).body
    assert [(e["kind"], e["doc"]) for e in body["events"]] == [
        ("ietf.last_call", FOO), ("ietf.id_action", FOO), ("ietf.other_notice", None), ("ietf.state_change", BAR),
    ]
    foo, bar = body["documents"]  # the milestone first, although BAR moved later
    assert foo == {
        "name": FOO, "doc": f"{FOO}-04", "title": f"Title of {FOO}", "state": "In WG Last Call", "url": f"{BASE}/doc/{FOO}/",
        "changes": 2, "milestone": True, "latest": foo["latest"],
        "conversations": [{"id": a.conversation_id, "subject": f"[{WG}] WGLC: {FOO}", "web_url": f"{WEB}/conversations/{a.conversation_id}"}],
    }
    assert (bar["name"], bar["state"], bar["changes"], bar["milestone"], bar["conversations"]) == (
        BAR, "Publication Requested", 1, False, [])
    assert body["counts"]["documents"] == 2

    text = render_digest_text(body, "en")
    section = text[text.index("[Procedural updates]"):]
    assert section.index(f"* {FOO}-04 [In WG Last Call] Title of {FOO}") < section.index(f"* {BAR}-07 [Publication Requested]")
    assert section.index(f"* {BAR}-07") < section.index("- Other notice: WG meeting schedule")  # the rest comes last
    assert f"  - Last Call {FOO}-04: {FOO}: WG Document → In WG Last Call" in section
    assert f"    Mail notice: {notice.url}" in section
    assert f"  Conversation: [{WG}] WGLC: {FOO}\n    {WEB}/conversations/{a.conversation_id}" in section
    assert section.count(f"{BASE}/doc/{FOO}/") == 1  # the document link, not repeated on each change
    assert f"  会話: [{WG}] WGLC: {FOO}" in render_digest_text(body, "ja")
    html = render_digest_html(body, "en")
    assert f'<h3><a href="{BASE}/doc/{FOO}/">{FOO}-04 [In WG Last Call] Title of {FOO}</a></h3>' in html
    assert f'Conversation: <a href="{WEB}/conversations/{a.conversation_id}">' in html

    # IETF_DATATRACKER=off: still grouped by the draft named in the events, but no stale state, title or link
    off = build_digest(sf, make_settings(ietf_datatracker="off"), client=None, profile=prof(), now=NOW).body
    assert all((d["state"], d["title"], d["url"]) == (None, None, None) for d in off["documents"])
    assert f"* {FOO}\n" in render_digest_text(off, "en")


def test_digest_made_before_grouping_still_renders_flat(session, sf, srcs):
    _moved_documents(session, srcs)
    body = build_digest(sf, make_settings(), client=None, profile=prof(), now=NOW).body
    old = {**body, "events": [{k: v for k, v in e.items() if k != "doc"} for e in body["events"]]}
    del old["documents"]
    text = render_digest_text(old, "en")
    assert f"\n- Last Call {FOO}-04: " in text and "\n* draft-" not in text
    assert "<h3>" not in render_digest_html(old, "en").split("Procedural updates")[1]


def test_digest_page_groups_procedural_updates(session, srcs, tmp_path: Path):
    a, _notice, _other = _moved_documents(session, srcs)
    build_digest(get_session_factory(), make_settings(), client=None, profile=prof(), now=NOW)
    prof_path = tmp_path / "profile.yaml"
    prof_path.write_text("profile:\n  language: en\n")
    app = create_app(make_settings(session_secret=SECRET, web_password_hash="", profile_path=str(prof_path)), get_session_factory())
    page = TestClient(app, base_url=WEB).get("/").text
    assert page.count('<h3 class="document">') == 2
    assert f'<a href="/conversations/{a.conversation_id}">[{WG}] WGLC: {FOO}</a>' in page
    api = TestClient(app, base_url=WEB).get("/api/digests/latest").json()
    assert [d["name"] for d in api["body"]["documents"]] == [FOO, BAR]


def test_conversation_page_and_api_show_the_process_state(session, srcs, tmp_path: Path):
    ml, dt = srcs
    document(session, FOO, WG_LC, rev="04")
    a = msg(session, ml, f"[{WG}] WGLC: {FOO}")
    session.add(ConversationState(
        conversation_id=a.conversation_id, language="en", version=1, covered_item_ids=[a.id], prompt_version="state-v1",
        model="m", last_item_published_at=T0,
        state_json={"status_line": "s", "issues": [], "agreed": [], "open_questions": [], "next": [],
                    "changed_since_last": None, "sources_used": [], "sources": [],
                    "process_state": {"doc": f"{FOO}-03", "state": "WG Document", "state_type": "draft-stream-ietf", "since": None}},
    ))
    session.commit()
    prof_path = tmp_path / "profile.yaml"
    prof_path.write_text("profile:\n  language: en\n")

    def get(**kw):
        app = create_app(make_settings(session_secret=SECRET, web_password_hash="", profile_path=str(prof_path), **kw),
                         get_session_factory())
        c = TestClient(app, base_url=WEB, follow_redirects=False)
        return c.get(f"/conversations/{a.conversation_id}").text, c.get(f"/api/conversations/{a.conversation_id}").json()

    page, api = get()
    assert "In WG Last Call" in page and f'href="{BASE}/doc/{FOO}/"' in page
    assert f"When this version was made: [WG Document] {FOO}-03" in page
    assert api["process"][0]["state"] == "In WG Last Call" and api["state"]["process_state"]["state"] == "WG Document"
    page_off, api_off = get(ietf_datatracker="off")
    assert api_off["process"] == [] and f'href="{BASE}/doc/{FOO}/"' not in page_off
