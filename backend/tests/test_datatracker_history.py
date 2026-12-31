"""Datatracker document history (specs/ext-datatracker.md, stage 3b preparation): ``fetch_history``.

The docevent resource has NOT been checked against the real API; the synthetic responses below follow the
spec's assumed shape (Tastypie ``/api/v1/doc/docevent/?doc__name=…&time__gt=…``, ``meta.next`` paging). HTTP
is httpx.MockTransport only (draft-ietf-example-wg-*, the made-up WG example-wg). Nothing connects outside
and nothing is written to the database.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from test_datatracker import BASE, CONTACT, FOO, make_settings

from sounding.sources.base import SourceError, SourceSkipped
from sounding.sources.datatracker import DatatrackerAdapter, History, HistoryEvent, last_call_deadline

SINCE = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)


def dev(eid, time, etype, rev="04", **extra):
    # The assumed docevent object: the fields we read plus the ones we must never keep (desc, by).
    return {
        "id": eid, "time": time, "type": etype, "rev": rev, "doc": f"/api/v1/doc/document/{FOO}/",
        "desc": "State changed by Jane Chair <chair@example.org>", "by": "/api/v1/person/person/77/",
        "resource_uri": f"/api/v1/doc/docevent/{eid}/", **extra,
    }


EVENTS = [
    dev(103, "2026-10-03T09:00:00Z", "sent_last_call", expires="2026-10-17T23:59:00Z"),
    dev(101, "2026-10-01T10:00:00Z", "new_revision"),
    dev(102, "2026-10-02T08:00:00Z", "changed_state"),
    dev(100, "2026-09-30T10:00:00Z", "new_revision", rev="03"),  # before SINCE: dropped even if served
]


class FakeHistory:
    def __init__(self, events=EVENTS, page_size=None):
        self.events = list(events)
        self.page_size = page_size
        self.requests: list[httpx.Request] = []
        self.response: httpx.Response | None = None

    def __call__(self, request):
        self.requests.append(request)
        parts = urlsplit(str(request.url))
        if parts.path != "/api/v1/doc/docevent/":
            return httpx.Response(404)
        if self.response is not None:
            return self.response
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert q["format"] == "json" and "order_by" not in q
        objs = [e for e in self.events if e["doc"].rstrip("/").endswith(q["doc__name"])]
        limit, offset = self.page_size or int(q.get("limit", 20)), int(q.get("offset", 0))
        page = objs[offset:offset + limit]
        nxt = None
        if offset + limit < len(objs):
            q["offset"] = str(offset + limit)
            nxt = parts.path + "?" + "&".join(f"{k}={v}" for k, v in q.items())
        return httpx.Response(200, json={"meta": {"limit": limit, "offset": offset, "next": nxt,
                                                  "total_count": len(objs)}, "objects": page})


def adapter(fake, **kw):
    return DatatrackerAdapter(make_settings(**kw), transport=httpx.MockTransport(fake))


def test_history_is_sorted_filtered_and_keeps_no_people():
    fake = FakeHistory()
    a = adapter(fake)
    h = a.fetch_history(FOO, SINCE)
    assert [e.id for e in h.events] == [101, 102, 103]
    assert [e.type for e in h.events] == ["new_revision", "changed_state", "sent_last_call"]
    assert h.events[2].expires == datetime(2026, 10, 17, 23, 59, tzinfo=UTC)
    assert h.requests == 1 and a.requests == 1
    q = parse_qs(urlsplit(str(fake.requests[0].url)).query)
    assert q["doc__name"] == [FOO] and q["time__gt"] == ["2026-10-01T00:00:00"]
    assert str(fake.requests[0].url).startswith(BASE + "/api/v1/doc/docevent/")
    # Only the reduced fields exist: no desc, no person
    assert set(HistoryEvent.__dataclass_fields__) == {"id", "time", "type", "rev", "expires"}
    assert "example.org" not in repr(h) and "person" not in repr(h)


def test_history_without_since_has_no_time_filter():
    fake = FakeHistory()
    h = adapter(fake).fetch_history(FOO)
    assert [e.id for e in h.events] == [100, 101, 102, 103]
    assert "time__gt" not in parse_qs(urlsplit(str(fake.requests[0].url)).query)


def test_history_paging_dedupes_and_caps_pages():
    fake = FakeHistory(page_size=1)
    h = adapter(fake, datatracker_max_pages=5).fetch_history(FOO, SINCE)
    assert [e.id for e in h.events] == [101, 102, 103] and h.requests == 4
    with pytest.raises(SourceError) as exc:
        adapter(FakeHistory(page_size=1), datatracker_max_pages=2).fetch_history(FOO, SINCE)
    assert exc.value.code == "too_many_pages"


@pytest.mark.parametrize("obj", [
    "not-an-object",
    {"time": "2026-10-02T08:00:00Z", "type": "changed_state"},  # no id
    {"id": True, "time": "2026-10-02T08:00:00Z", "type": "x"},
    {"id": 1, "time": None, "type": "x"},
    {"id": 1, "time": "yesterday", "type": "x"},
    {"id": 1, "time": "2026-10-02T08:00:00Z", "type": ""},
    {"id": 1, "time": "2026-10-02T08:00:00Z", "type": "x", "rev": 4},
    {"id": 1, "time": "2026-10-02T08:00:00Z", "type": "x", "expires": 12},
])
def test_unexpected_event_shape_fails(obj):
    fake = FakeHistory()
    fake.response = httpx.Response(200, json={"meta": {"next": None}, "objects": [obj]})
    with pytest.raises(SourceError) as exc:
        adapter(fake).fetch_history(FOO, SINCE)
    assert exc.value.code == "unexpected_response"


@pytest.mark.parametrize("resp, code", [
    (httpx.Response(500), "http_500"),
    (httpx.Response(429, headers={"retry-after": "120"}), "http_429"),
    (httpx.Response(200, content=b"{not json"), "unexpected_response"),
    (httpx.Response(200, json={"objects": []}), "unexpected_response"),  # no meta
    (httpx.Response(200, json={"meta": {"next": "https://elsewhere.example.net/api/v1/doc/docevent/"},
                                "objects": []}), "unexpected_response"),  # paging to another host
])
def test_http_failures_use_the_fixed_codes(resp, code):
    fake = FakeHistory()
    fake.response = resp
    with pytest.raises(SourceError) as exc:
        adapter(fake).fetch_history(FOO, SINCE)
    assert exc.value.code == code


def test_no_contact_and_bad_name_make_no_request(caplog):
    fake = FakeHistory()
    with pytest.raises(SourceSkipped) as skipped:
        adapter(fake, fetch_contact="").fetch_history(FOO, SINCE)
    assert skipped.value.code == "fetch_contact_not_set"
    for bad in ("", "Draft-Upper", "draft-x/../../state", "draft x"):
        with pytest.raises(SourceError):
            adapter(fake).fetch_history(bad, SINCE)
    assert fake.requests == []
    with caplog.at_level(logging.DEBUG):
        adapter(FakeHistory()).fetch_history(FOO, SINCE)
    assert CONTACT not in caplog.text


def test_naive_since_is_utc():
    fake = FakeHistory()
    adapter(fake).fetch_history(FOO, datetime(2026, 10, 1, 9, 0))
    assert parse_qs(urlsplit(str(fake.requests[0].url)).query)["time__gt"] == ["2026-10-01T09:00:00"]


def test_last_call_deadline():
    def ev(eid, day, expires=None):
        return HistoryEvent(eid, datetime(2026, 10, day, tzinfo=UTC), "x", None, expires)

    lc = datetime(2026, 10, 17, tzinfo=UTC)
    now = datetime(2026, 10, 5, tzinfo=UTC)
    assert last_call_deadline(History(FOO, [ev(1, 1), ev(2, 3, lc), ev(3, 4)]), now) == lc
    assert last_call_deadline(History(FOO, [ev(1, 1, lc), ev(2, 3, datetime(2026, 10, 4, tzinfo=UTC))]), now) is None
    assert last_call_deadline(History(FOO, [ev(1, 1)]), now) is None
    assert last_call_deadline(History(FOO, []), now) is None
