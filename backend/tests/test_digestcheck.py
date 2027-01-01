"""Digest quality checks (sounding.digestcheck): missing source links, empty summaries, duplicates."""

from __future__ import annotations

import copy
import logging
from datetime import UTC, datetime

from test_digest import _full_body, add_state, build, sf  # noqa: F401  (fixture)
from sqlalchemy import select
from test_select import msg

from sounding.cli import main
from sounding.config import get_settings
from sounding.digestcheck import check_digest, format_problems
from sounding.models import Digest, Source

GOOD = {
    "period": {"start": "2026-10-01T07:00+09:00", "end": "2026-10-02T07:00+09:00", "tz": "Asia/Tokyo"},
    "language": "en", "generated_at": "2026-10-02T03:00:00+00:00", "quiet": False, "health": [],
    "conversations": [
        {"id": 1, "list": "sidrops", "subject": "[sidrops] ASPA", "state": {"version": 1, "status_line": "WGLC in progress", "changed_since_last": None},
         "new_messages": 2, "participants": ["Alice"], "score": 2.0,
         "web_url": "https://digest.example.com/conversations/1", "latest_url": "https://mailarchive.example.com/1"},
        {"id": 2, "list": "sidrops", "subject": "[sidrops] Other", "state": None, "new_messages": 1, "participants": [], "score": 1.0,
         "web_url": "https://digest.example.com/conversations/2", "latest_url": "https://mailarchive.example.com/2"},
    ],
    "events": [
        {"kind": "ietf.last_call", "label": "Last Call", "ref": "draft-ietf-sidrops-aspa-19", "title": "Last Call",
         "occurred_at": "2026-10-01T12:00+00:00", "url": "https://mailarchive.example.com/3", "list": "sidrops"},
        {"kind": "ietf.id_action", "label": "New draft", "ref": "draft-ietf-sidrops-aspa-19", "title": "I-D Action",
         "occurred_at": "2026-10-01T13:00+00:00", "url": "https://mailarchive.example.com/4", "list": "sidrops"},
    ],
    "items": [
        {"id": 10, "title": "RPKI report", "url": "https://blog.example.com/10", "feed": "https://blog.example.com/feed", "summary": "Short."},
        {"id": 11, "title": "Not summarized", "url": "https://blog.example.com/11", "feed": "https://blog.example.com/feed", "summary": None},
    ],
    "counts": {},
}


def body(**changes):
    b = copy.deepcopy(GOOD)
    for k, v in changes.items():
        b[k] = v
    return b


def kinds(problems):
    return [(p["kind"], p["where"].split(" ")[0]) for p in problems]


def test_good_body_and_quiet_body_have_no_problem():
    assert check_digest(copy.deepcopy(GOOD)) == []
    assert check_digest(body(conversations=[], events=[], items=[], quiet=True)) == []
    assert format_problems([]) == "quality: ok"


def test_null_state_and_null_summary_are_not_problems():
    # not summarized yet (LLM_PROVIDER=none) is expected, not a quality defect
    b = body()
    b["conversations"][0]["state"] = None
    b["items"][0]["summary"] = None
    assert check_digest(b) == []


def test_missing_source_links():
    b = body()
    b["conversations"][0]["latest_url"] = None
    b["conversations"][1]["web_url"] = ""
    b["events"][1]["url"] = None
    b["items"][1]["url"] = "  "
    problems = check_digest(b)
    assert kinds(problems) == [
        ("missing_link", "conversations[0]"), ("missing_link", "conversations[1]"),
        ("missing_link", "events[1]"), ("missing_link", "items[1]"),
    ]
    assert problems[0]["detail"] == "no latest_url" and problems[1]["detail"] == "no web_url"


def test_empty_summaries():
    b = body()
    b["conversations"][0]["state"] = {"version": 1, "status_line": " \n", "changed_since_last": ""}
    b["items"][0]["summary"] = ""
    assert kinds(check_digest(b)) == [
        ("empty_summary", "conversations[0]"), ("empty_summary", "conversations[0]"), ("empty_summary", "items[0]"),
    ]


def test_duplicates():
    b = body()
    b["conversations"].append(copy.deepcopy(b["conversations"][0]))
    b["events"].append(dict(b["events"][0], url="https://MAILARCHIVE.example.com/3/#x", ref="DRAFT-ietf-sidrops-aspa-19"))
    b["items"].append(copy.deepcopy(b["items"][0]))  # same id
    b["items"].append(dict(b["items"][0], id=12, url="https://blog.example.com/10/"))  # other id, same page
    problems = check_digest(b)
    assert kinds(problems) == [
        ("duplicate", "conversations[2]"), ("duplicate", "events[2]"), ("duplicate", "items[2]"), ("duplicate", "items[3]"),
    ]
    assert [p["detail"] for p in problems] == [
        "same conversation as conversations[0]", "same event as events[0]", "same article as items[0]", "same link as items[0]",
    ]
    text = format_problems(problems)
    assert text.startswith("quality: 4 problem(s)") and "- duplicate: items[3] id=12: same link as items[0]" in text


def test_events_without_link_or_ref_are_not_called_duplicates():
    b = body()
    b["events"] = [dict(b["events"][0], url=None, ref=None), dict(b["events"][0], url=None, ref=None)]
    assert kinds(check_digest(b)) == [("missing_link", "events[0]"), ("missing_link", "events[1]")]


def test_detail_never_contains_summary_text():
    b = body()
    b["items"].append(dict(b["items"][0], id=13, url=None, summary="Secret summary text"))
    assert all("Secret" not in p["detail"] and "Secret" not in p["where"] for p in check_digest(b))


# --- in build_digest and the CLI ----------------------------------------------------------------------

def test_built_digest_is_checked(session, sf, caplog):
    full, _ = _full_body(session, sf)
    assert check_digest(full) == [] and full["counts"]["quality_problems"] == 0

    wg = session.scalar(select(Source).where(Source.key == "sidrops"))
    a = msg(session, wg, "[sidrops] No archive link", author="Dana", hours=4)
    a.url = None
    session.commit()
    add_state(session, a.conversation_id, status_line="   ")
    caplog.set_level(logging.WARNING, logger="sounding.digest")
    b = build(sf).body
    assert b["counts"]["quality_problems"] == 2
    problems = [p for p in check_digest(b) if f"id={a.conversation_id}" in p["where"]]
    assert [p["kind"] for p in problems] == ["missing_link", "empty_summary"]
    logged = [r.getMessage() for r in caplog.records if "quality" in r.getMessage()]
    assert len(logged) == 2 and "missing_link" in logged[0] and "empty_summary" in logged[1]


def test_cli_show_digest_check(session, monkeypatch, capsys):
    monkeypatch.setenv("LLM_PROVIDER", "none")
    get_settings.cache_clear()
    bad = body()
    bad["items"][0]["summary"] = ""
    when = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)
    ok = Digest(period_start=when.replace(day=1), period_end=when.replace(day=2), language="en", body_json=body())
    ng = Digest(period_start=when, period_end=when.replace(day=3), language="en", body_json=bad)
    session.add_all([ok, ng])
    session.commit()
    try:
        assert main(["show-digest", str(ok.id), "--check"]) == 0
        assert capsys.readouterr().out.rstrip().endswith("quality: ok")
        assert main(["show-digest", str(ng.id), "--check"]) == 1
        out = capsys.readouterr().out
        assert "quality: 1 problem(s)" in out and "- empty_summary: items[0] id=10: summary is empty" in out
        assert main(["show-digest", str(ng.id)]) == 0  # without --check: unchanged
        assert "quality" not in capsys.readouterr().out
    finally:
        get_settings.cache_clear()
