"""Datatracker source (specs/ext-datatracker.md, stage 1): adapter, snapshot diff, fetch job and digest.

Real Postgres; HTTP is httpx.MockTransport serving a synthetic API (draft-ietf-example-wg-*, the made-up WG
example-wg). Nothing connects outside.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select, text

from sounding.config import Settings
from sounding.db import get_engine, get_session_factory
from sounding.digest import EVENT_LABELS, build_digest, render_digest_text
from sounding.documents import kind_for
from sounding.jobs import default_adapters, run_fetch
from sounding.models import Document, Event, Item, JobRun, Source
from sounding.profile import Profile, sync_sources
from sounding.sources.datatracker import DatatrackerAdapter, prefix_is_specific, retry_after_until

BASE = "https://datatracker.example.org"
CONTACT = "contact-dt-41c2@example.net"
WG = "example-wg"
PREFIX = "draft-ietf-example-wg-"
FOO = "draft-ietf-example-wg-foo"
BAR = "draft-ietf-example-wg-bar"
ADDR = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# The 07:00 JST digest that ends at 2026-10-01 22:00 UTC covers 2026-09-30 22:00 .. 2026-10-01 22:00 UTC.
FETCH_1 = datetime(2026, 10, 1, 1, 0, tzinfo=UTC)
FETCH_2 = datetime(2026, 10, 1, 16, 0, tzinfo=UTC)
DIGEST_NOW = datetime(2026, 10, 2, 3, 0, tzinfo=UTC)

STATES = [
    ("1", "draft", "active", "Active"),
    ("2", "draft", "rfc", "RFC"),
    ("10", "draft-stream-ietf", "wg-doc", "WG Document"),
    ("11", "draft-stream-ietf", "wg-lc", "In WG Last Call"),
    ("12", "draft-stream-ietf", "c-adopt", "Call For Adoption By WG Issued"),
    ("20", "draft-iesg", "pub-req", "Publication Requested"),
    ("21", "draft-iesg", "lc", "In Last Call"),
    ("30", "draft-iesg", "x-new", ""),  # unnamed: the slug becomes the label
]


def state_uri(sid: str) -> str:
    return f"/api/v1/doc/state/{sid}/"


def doc(name, rev="03", states=("1", "10"), time="2026-09-30T10:00:00Z", **extra):
    # Shaped like the real /api/v1/doc/document/ objects (stage 0, 2026-12-31): UTC times with "Z",
    # rfc / rfc_number null even for published drafts.
    return {
        "name": name, "rev": rev, "title": f"Title of {name}", "group": "/api/v1/group/group/999/",
        "stream": "/api/v1/name/streamname/ietf/", "states": [state_uri(s) for s in states], "time": time,
        "type": "/api/v1/name/doctypename/draft/", "rfc": None, "rfc_number": None, "shepherd": None,
        # never stored: the abstract and anything about people
        "abstract": "SECRET-ABSTRACT text", "notify": "chair@example.org", "ad": "/api/v1/person/person/77/",
        **extra,
    }


class FakeDatatracker:
    """Serves /api/v1/doc/state/ and /api/v1/doc/document/ with limit/offset paging and meta.next."""

    def __init__(self):
        self.groups: dict[str, list[dict]] = {WG: [doc(FOO), doc(BAR, rev="00", states=("1", "12"))]}
        self.requests: list[httpx.Request] = []
        self.fail: dict[str, object] = {}  # "group:<wg>" / "prefix:<p>" / "states" -> status int | callable | exception
        self.doc_page_size: int | None = None  # serve fewer documents per page than asked

    def _page(self, request, objects, page_size=None):
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        limit, offset = page_size or int(q.get("limit", 20)), int(q.get("offset", 0))
        page = objects[offset:offset + limit]
        nxt = None
        if offset + limit < len(objects):
            q["offset"] = str(offset + limit)
            nxt = urlsplit(str(request.url)).path + "?" + "&".join(f"{k}={v}" for k, v in q.items())
        meta = {"limit": limit, "offset": offset, "next": nxt, "total_count": len(objects)}
        return httpx.Response(200, json={"meta": meta, "objects": page})

    def _failure(self, key, request):
        f = self.fail.get(key)
        if f is None:
            return None
        if isinstance(f, int):
            return httpx.Response(f)
        if isinstance(f, Exception):
            raise f
        return f(request)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        parts = urlsplit(str(request.url))
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if parts.path == "/api/v1/doc/state/":
            if (r := self._failure("states", request)) is not None:
                return r
            objs = [{"resource_uri": state_uri(i), "id": int(i), "slug": s, "name": n, "type": f"/api/v1/doc/statetype/{t}/"}
                    for i, t, s, n in STATES]
            return self._page(request, objs)
        if parts.path == "/api/v1/doc/document/":
            # The real API answers 400 to order_by=time ("does not allow ordering"; stage 0, 2026-12-31).
            assert q["format"] == "json" and q["type"] == "draft" and "order_by" not in q
            if "group__acronym" in q:
                key = f"group:{q['group__acronym']}"
                objs = self.groups.get(q["group__acronym"], [])
            else:
                key = f"prefix:{q['name__startswith']}"
                objs = [d for ds in self.groups.values() for d in ds if d["name"].startswith(q["name__startswith"])]
            if (r := self._failure(key, request)) is not None:
                return r
            return self._page(request, objs, self.doc_page_size)
        return httpx.Response(404)

    def doc_requests(self):
        return [r for r in self.requests if urlsplit(str(r.url)).path == "/api/v1/doc/document/"]


def make_settings(**kw) -> Settings:
    base = dict(
        database_url="postgresql+psycopg://u:p@localhost:1/none", fetch_contact=CONTACT,
        identity_secret="unit-test-identity-secret-0123456789", profile_path="/nonexistent/profile.yaml",
        ietf_datatracker_base=BASE, tz="Asia/Tokyo", public_base_url="https://digest.example.com",
    )
    base.update(kw)
    return Settings(_env_file=None, **base)


def prof(wgs=(WG,), drafts=(PREFIX,)) -> Profile:
    return Profile.model_validate({"ietf": {"working_groups": list(wgs), "drafts": list(drafts)}})


class Env:
    def __init__(self, session, profile=None, **settings_kw):
        self.session = session
        self.fake = FakeDatatracker()
        self.settings = make_settings(**settings_kw)
        self.profile = profile or prof()

    def run(self, now):
        adapter = DatatrackerAdapter(self.settings, transport=httpx.MockTransport(self.fake))  # one per run, like the worker
        try:
            return run_fetch(get_session_factory(), self.settings, adapters={"datatracker": adapter}, profile=self.profile, now=now)
        finally:
            adapter.close()

    def docs(self):
        self.session.expire_all()
        return {d.name: d for d in self.session.scalars(select(Document))}

    def events(self):
        self.session.expire_all()
        return self.session.scalars(select(Event).order_by(Event.id)).all()

    def set_doc(self, name, **changes):
        for d in self.fake.groups[WG]:
            if d["name"] == name:
                d.update(changes)


@pytest.fixture
def env(session):
    return Env(session)


# --- pure helpers -----------------------------------------------------------------------------------

def test_prefix_is_specific():
    for good in ("draft-ietf-sidrops-", "draft-example-foo", "draft-ietf-example-wg-", " Draft-IETF-Idr-Foo "):
        assert prefix_is_specific(good), good
    for bad in ("draft-", "draft-ietf-", "draft-ietf", "rfc9999", "draft-ietf-%-", "draft--x-", ""):
        assert not prefix_is_specific(bad), bad


def test_retry_after_until():
    now = datetime(2026, 10, 1, tzinfo=UTC)
    assert retry_after_until("120", now) == now + timedelta(seconds=120)
    assert retry_after_until("Thu, 01 Oct 2026 02:00:00 GMT", now) == now + timedelta(hours=2)
    assert retry_after_until("99999999", now) == now + timedelta(days=7)  # capped
    for none in (None, "", "soon", "Wed, 30 Sep 2026 00:00:00 GMT", "0"):
        assert retry_after_until(none, now) is None, none


def test_kind_mapping():
    assert kind_for("draft-stream-ietf", "c-adopt") == "ietf.wg_adoption_call"
    assert kind_for("draft-stream-ietf", "wg-lc") == kind_for("draft-iesg", "lc") == "ietf.last_call"
    assert kind_for("draft-iesg", "approved") == kind_for("draft", "rfc") == "ietf.publication"
    assert kind_for("draft-iesg", "ad-eval") == kind_for("draft", "expired") == "ietf.state_change"
    assert set(EVENT_LABELS["ja"]) == set(EVENT_LABELS["en"]) and "ietf.state_change" in EVENT_LABELS["ja"]


# --- sources ----------------------------------------------------------------------------------------

def test_sync_sources_adds_datatracker_rows_and_disables_them_when_off(session):
    p = Profile.model_validate({"ietf": {"working_groups": [WG], "drafts": [PREFIX, "draft-"], "extra_lists": ["ops-talk"]}})
    sync_sources(session, p, datatracker_base=BASE)
    rows = {(s.kind, s.key): s for s in session.scalars(select(Source))}
    assert set(rows) == {
        ("ietf_mail", WG), ("ietf_mail", "ops-talk"),
        ("datatracker", f"group:{WG}"), ("datatracker", f"prefix:{PREFIX}"), ("datatracker", "prefix:draft-"),
    }
    assert rows[("datatracker", f"group:{WG}")].url == f"{BASE}/group/{WG}/documents/"
    assert rows[("datatracker", f"prefix:{PREFIX}")].url.startswith(f"{BASE}/doc/search?name={PREFIX}")
    sync_sources(session, p, datatracker_base=None)  # IETF_DATATRACKER=off
    assert all(not s.enabled for s in session.scalars(select(Source).where(Source.kind == "datatracker")))
    assert all(s.enabled for s in session.scalars(select(Source).where(Source.kind == "ietf_mail")))


def test_default_adapters_order_and_switch():
    on = default_adapters(make_settings())
    off = default_adapters(make_settings(ietf_datatracker="off"))
    try:
        assert list(on) == ["ietf_mail", "datatracker", "rss"] and list(off) == ["ietf_mail", "rss"]
    finally:
        for a in [*on.values(), *off.values()]:
            a.close()


# --- first fetch, diff, idempotency -----------------------------------------------------------------

def test_first_fetch_makes_documents_and_no_events(env):
    outs = env.run(FETCH_1)
    assert [(o.key, o.status) for o in outs] == [(f"group:{WG}", "ok"), (f"prefix:{PREFIX}", "ok")]
    assert outs[0].counts == {"documents": 2, "new_documents": 2, "changed": 0, "events": 0, "requests": 2}
    assert outs[1].counts["new_documents"] == 0 and outs[1].counts["requests"] == 1  # state table read once per run
    docs = env.docs()
    assert set(docs) == {FOO, BAR} and env.events() == []
    foo = docs[FOO]
    assert (foo.rev, foo.title, foo.group_acronym, foo.stream) == ("03", f"Title of {FOO}", WG, "ietf")
    assert foo.states == {"draft": {"slug": "active", "name": "Active"}, "draft-stream-ietf": {"slug": "wg-doc", "name": "WG Document"}}
    assert foo.dt_updated_at == datetime(2026, 9, 30, 10, tzinfo=UTC)
    assert foo.first_seen_at == foo.last_seen_at == FETCH_1
    # headers: the User-Agent carries the contact, JSON is asked for
    r = env.fake.requests[0]
    assert CONTACT in r.headers["user-agent"] and r.headers["accept"] == "application/json"
    assert len(env.fake.requests) == 3


def test_changes_make_one_event_each_even_from_two_sources_and_reruns(env):
    env.run(FETCH_1)
    env.set_doc(FOO, rev="04", states=[state_uri("1"), state_uri("11")], time="2026-10-01T15:00:00")
    outs = env.run(FETCH_2)
    assert [o.counts["events"] for o in outs] == [2, 0]  # the prefix source sees no change any more
    evs = env.events()
    assert sorted((e.kind, e.ref) for e in evs) == [("ietf.id_action", f"{FOO}-04"), ("ietf.last_call", f"{FOO}-04")]
    for e in evs:
        assert e.item_id is None and e.conversation_id is None and e.dedupe_key.startswith(f"dt:{FOO}:")
        assert e.occurred_at == datetime(2026, 10, 1, 15, tzinfo=UTC)
        assert e.data["origin"] == "datatracker" and e.data["group"] == WG and e.data["url"] == f"{BASE}/doc/{FOO}/"
    lc = next(e for e in evs if e.kind == "ietf.last_call")
    assert lc.data["state_type"] == "draft-stream-ietf"
    assert lc.data["from"] == {"slug": "wg-doc", "name": "WG Document"} and lc.data["to"] == {"slug": "wg-lc", "name": "In WG Last Call"}
    assert env.docs()[FOO].rev == "04" and env.docs()[FOO].updated_at == FETCH_2
    # the same answers again: nothing new
    env.run(FETCH_2 + timedelta(hours=1))
    assert len(env.events()) == 2 and len(env.docs()) == 2
    # a source alone (e.g. only the prefix) reporting the same change again cannot duplicate it either
    env.session.execute(text("UPDATE documents SET rev = '03', states = :s WHERE name = :n"),
                        {"s": json.dumps({"draft": {"slug": "active", "name": "Active"}, "draft-stream-ietf": {"slug": "wg-doc", "name": "WG Document"}}), "n": FOO})
    env.session.commit()
    env.run(FETCH_2 + timedelta(hours=2))
    assert len(env.events()) == 2


def test_state_change_kinds_and_unnamed_state(env):
    env.run(FETCH_1)
    env.set_doc(BAR, states=[state_uri("1"), state_uri("10"), state_uri("30")], time="2026-10-01T12:00:00")
    env.run(FETCH_2)
    evs = env.events()
    assert sorted(e.kind for e in evs) == ["ietf.state_change", "ietf.state_change"]
    iesg = next(e for e in evs if e.data["state_type"] == "draft-iesg")
    assert iesg.data["from"] is None and iesg.data["to"] == {"slug": "x-new", "name": "x-new"}


def test_prefix_only_document_keeps_no_group_and_group_is_not_erased(session):
    e = Env(session, profile=prof(wgs=(), drafts=(PREFIX,)))
    e.run(FETCH_1)
    assert {d.group_acronym for d in e.docs().values()} == {None}
    e.profile = prof()
    e.run(FETCH_2)
    assert {d.group_acronym for d in e.docs().values()} == {WG}
    e.profile = prof(wgs=(), drafts=(PREFIX,))
    e.set_doc(FOO, rev="04")
    e.run(FETCH_2 + timedelta(hours=1))
    assert e.docs()[FOO].group_acronym == WG and e.docs()[FOO].rev == "04"


def test_truncation_counts_the_rest(session):
    e = Env(session, profile=prof(drafts=()), datatracker_max_docs_per_source=1)
    (out,) = e.run(FETCH_1)
    assert out.status == "ok" and out.counts["documents"] == 1 and out.counts["truncated"] == 1


def test_paging_follows_next_and_caps_pages(session):
    e = Env(session, profile=prof(drafts=()), datatracker_max_docs_per_source=2)
    e.fake.groups[WG] = [doc(f"draft-ietf-example-wg-d{i}") for i in range(5)]
    (out,) = e.run(FETCH_1)
    # the per-source cap is also the page size: one request, the rest counted
    assert out.counts["documents"] == 2 and out.counts["truncated"] == 3 and len(e.fake.doc_requests()) == 1
    assert parse_qs(urlsplit(str(e.fake.doc_requests()[0].url)).query)["limit"] == ["2"]
    # a server that pages smaller than asked: meta.next is followed, up to DATATRACKER_MAX_PAGES
    session.execute(text("TRUNCATE documents, events"))
    session.commit()
    e.fake.doc_page_size = 2
    e.settings = make_settings(datatracker_max_pages=2)
    (out,) = e.run(FETCH_1)
    assert out.status == "failed" and out.error == "too_many_pages" and e.docs() == {}
    e.settings = make_settings(datatracker_max_pages=3)
    e.fake.requests.clear()
    (out,) = e.run(FETCH_1)
    assert out.status == "ok" and out.counts["documents"] == 5 and len(e.docs()) == 5 and len(e.fake.doc_requests()) == 3


# --- failures ---------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "failure, code",
    [
        (500, "http_500"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (lambda r: httpx.Response(200, content=b"{not json"), "unexpected_response"),
        (lambda r: httpx.Response(200, json=[1, 2]), "unexpected_response"),
        (lambda r: httpx.Response(200, json={"meta": {"next": None}, "objects": [{"name": FOO, "rev": "05", "states": []}]}), "unexpected_response"),
        (lambda r: httpx.Response(200, json={"meta": {"next": None}, "objects": [{**doc(FOO), "states": "x"}]}), "unexpected_response"),
        (lambda r: httpx.Response(200, json={"meta": {"next": "https://elsewhere.example.net/x"}, "objects": []}), "unexpected_response"),
    ],
)
def test_failed_source_writes_nothing_and_others_go_on(session, failure, code):
    e = Env(session, profile=prof(wgs=(WG, "other-wg"), drafts=()))
    e.fake.groups["other-wg"] = [doc("draft-ietf-other-wg-baz")]
    e.run(FETCH_1)
    e.set_doc(FOO, rev="04")
    e.fake.fail[f"group:{WG}"] = failure
    outs = e.run(FETCH_2)
    assert [(o.key, o.status, o.error) for o in outs] == [(f"group:{WG}", "failed", code), ("group:other-wg", "ok", None)]
    assert e.docs()[FOO].rev == "03" and e.docs()[FOO].last_seen_at == FETCH_1 and e.events() == []
    src = session.scalars(select(Source).where(Source.key == f"group:{WG}")).one()
    assert src.consecutive_failures == 1 and src.last_error == code
    # no server output in the database
    session.expire_all()
    stored = json.dumps([(r.error, r.counts) for r in session.scalars(select(JobRun))])
    assert "not json" not in stored and "elsewhere" not in stored


def test_failure_on_a_later_page_writes_nothing(session):
    e = Env(session, profile=prof(drafts=()))
    e.fake.groups[WG] = [doc(f"draft-ietf-example-wg-d{i}") for i in range(3)]
    calls = {"n": 0}

    def second_page_fails(request):
        calls["n"] += 1
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        if int(q.get("offset", 0)) > 0:
            return httpx.Response(502)
        nxt = urlsplit(str(request.url)).path + "?" + urlsplit(str(request.url)).query + "&offset=2"
        return httpx.Response(200, json={"meta": {"next": nxt, "total_count": 3}, "objects": e.fake.groups[WG][:2]})

    e.fake.fail[f"group:{WG}"] = second_page_fails
    (out,) = e.run(FETCH_1)
    assert out.status == "failed" and out.error == "http_502" and calls["n"] == 2 and e.docs() == {}


def test_rate_limit_skips_the_rest_and_respects_retry_after(session):
    e = Env(session, profile=prof(wgs=(WG, "zz-wg"), drafts=(PREFIX,)))
    e.fake.groups["zz-wg"] = [doc("draft-ietf-zz-wg-q")]
    e.fake.fail[f"group:{WG}"] = lambda r: httpx.Response(429, headers={"Retry-After": "3600"})
    outs = e.run(FETCH_1)
    assert [(o.key, o.status, o.error) for o in outs] == [
        (f"group:{WG}", "failed", "http_429"), ("group:zz-wg", "skipped", "rate_limited"), (f"prefix:{PREFIX}", "skipped", "rate_limited"),
    ]
    assert len(e.fake.doc_requests()) == 1
    src = session.scalars(select(Source).where(Source.key == f"group:{WG}")).one()
    assert src.cursor == {"retry_after": (FETCH_1 + timedelta(hours=1)).isoformat()}
    # before Retry-After: nothing is requested at all
    e.fake.requests.clear()
    e.fake.fail.clear()
    outs = e.run(FETCH_1 + timedelta(minutes=30))
    assert {o.error for o in outs} == {"rate_limited"} and e.fake.requests == []
    # after it: fetched again, and the mark is cleared
    outs = e.run(FETCH_1 + timedelta(hours=2))
    assert {o.status for o in outs} == {"ok"}
    session.expire_all()
    assert session.scalars(select(Source).where(Source.key == f"group:{WG}")).one().cursor is None


def test_503_without_retry_after_only_skips_this_run(session):
    e = Env(session, profile=prof(wgs=(WG, "zz-wg"), drafts=()))
    e.fake.groups["zz-wg"] = []
    e.fake.fail["states"] = 503
    outs = e.run(FETCH_1)
    assert [(o.status, o.error) for o in outs] == [("failed", "http_503"), ("skipped", "rate_limited")]
    e.fake.fail.clear()
    assert {o.status for o in e.run(FETCH_1 + timedelta(minutes=5))} == {"ok"}


# --- switches ---------------------------------------------------------------------------------------

def test_off_and_no_contact_make_no_request(session):
    e = Env(session, ietf_datatracker="off")
    assert e.run(FETCH_1) == [] and e.fake.requests == []
    e = Env(session, fetch_contact="change-me@example.com")
    outs = e.run(FETCH_1)
    assert {(o.status, o.error) for o in outs} == {("skipped", "fetch_contact_not_set")} and e.fake.requests == []


def test_too_broad_prefix_is_not_fetched(session):
    e = Env(session, profile=prof(wgs=(), drafts=("draft-ietf-", "draft-")))
    outs = e.run(FETCH_1)
    assert {(o.status, o.error) for o in outs} == {("skipped", "prefix_too_broad")} and e.fake.requests == []


# --- privacy ----------------------------------------------------------------------------------------

def test_no_people_abstract_or_contact_anywhere(env, caplog):
    caplog.set_level(logging.DEBUG)
    env.run(FETCH_1)
    env.set_doc(FOO, rev="04", states=[state_uri("1"), state_uri("11")], time="2026-10-01T15:00:00")
    env.fake.fail[f"group:{WG}"] = 500
    env.run(FETCH_2)
    env.fake.fail.clear()
    env.run(FETCH_2 + timedelta(hours=1))
    with get_engine().connect() as conn:
        tables = [r[0] for r in conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))]
        dump = ""
        for t in tables:
            dump += json.dumps([list(map(str, row)) for row in conn.execute(text(f'SELECT * FROM "{t}"'))])
    assert not ADDR.findall(dump) and "SECRET-ABSTRACT" not in dump and "person" not in dump
    assert CONTACT not in caplog.text


# --- digest -----------------------------------------------------------------------------------------

def test_digest_shows_datatracker_events_and_folds_the_mail_notice(env):
    sf = get_session_factory()
    env.run(FETCH_1)
    env.set_doc(FOO, rev="04", states=[state_uri("1"), state_uri("11")], time="2026-10-01T15:00:00")
    env.run(FETCH_2)
    # the I-D Action mail for the same revision, the same day, on the WG list
    s = env.session
    ml = s.scalars(select(Source).where(Source.kind == "ietf_mail", Source.key == WG)).one()
    it = Item(source_id=ml.id, external_id="m1", title=f"I-D Action: {FOO}-04.txt", published_at=datetime(2026, 10, 1, 14, tzinfo=UTC),
              url="https://mailarchive.example.com/m1", is_auto=True)
    other = Item(source_id=ml.id, external_id="m2", title="I-D Action: draft-ietf-example-wg-zap-00.txt",
                 published_at=datetime(2026, 10, 1, 14, tzinfo=UTC), url="https://mailarchive.example.com/m2", is_auto=True)
    s.add_all([it, other])
    s.flush()
    s.add_all([
        Event(source_id=ml.id, item_id=it.id, kind="ietf.id_action", ref=f"{FOO}-04", occurred_at=it.published_at),
        Event(source_id=ml.id, item_id=other.id, kind="ietf.id_action", ref="draft-ietf-example-wg-zap-00", occurred_at=other.published_at),
    ])
    s.commit()
    body = build_digest(sf, env.settings, client=None, profile=prof(), now=DIGEST_NOW).body
    rows = [(e["kind"], e["list"], e["title"], e["url"], e.get("mail_url")) for e in body["events"]]
    assert rows == [
        ("ietf.id_action", WG, "I-D Action: draft-ietf-example-wg-zap-00.txt", "https://mailarchive.example.com/m2", None),
        ("ietf.id_action", "datatracker", f"{FOO}: -03 → -04", f"{BASE}/doc/{FOO}/", "https://mailarchive.example.com/m1"),
        ("ietf.last_call", "datatracker", f"{FOO}: WG Document → In WG Last Call", f"{BASE}/doc/{FOO}/", None),
    ]
    text_ = render_digest_text(body, "ja")
    assert f"{BASE}/doc/{FOO}/" in text_ and "通知メール: https://mailarchive.example.com/m1" in text_


def test_digest_tracks_datatracker_events_by_group_or_prefix_only(env):
    sf = get_session_factory()
    env.run(FETCH_1)
    env.set_doc(BAR, states=[state_uri("1"), state_uri("10")], time="2026-10-01T15:00:00")
    env.run(FETCH_2)
    assert len(env.events()) == 1
    labels = [e["label"] for e in build_digest(sf, env.settings, client=None, profile=prof(), now=DIGEST_NOW).body["events"]]
    assert labels == ["Procedural state change"]
    # a profile that no longer tracks the WG or the prefix does not show it
    s = env.session
    s.execute(text("TRUNCATE selections, digests CASCADE"))
    s.commit()
    body = build_digest(sf, env.settings, client=None, profile=prof(wgs=("other",), drafts=("draft-other-thing-",)), now=DIGEST_NOW).body
    assert body["events"] == []
    s.execute(text("TRUNCATE selections, digests CASCADE"))
    s.commit()
    body = build_digest(sf, env.settings, client=None, profile=prof(wgs=(), drafts=(PREFIX,)), now=DIGEST_NOW).body
    assert [e["kind"] for e in body["events"]] == ["ietf.state_change"]


def test_status_shows_documents(env):
    from sounding.cli import format_status

    env.run(FETCH_1)
    env.session.expire_all()
    out = format_status(env.session, env.settings)
    assert "documents (Datatracker): 2" in out and f"datatracker group:{WG}:" in out
    assert env.session.scalar(select(func.count()).select_from(Document)) == 2
