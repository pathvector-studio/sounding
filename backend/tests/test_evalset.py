"""Evaluation set, stage A (specs/eval-set.md): case format, scorer, runner, records, prompt fingerprint.

No external LLM: the runner is driven by FakeProvider answering with the hand-written good outputs.
"""

import copy
import json
import re
from decimal import Decimal

import pytest

from sounding import evalset as ev
from sounding import state as st
from sounding.db import get_session_factory
from sounding.llm import FakeProvider, LLMClient

SPEC_CASES = {
    "wglc-chair-consensus", "plus-ones-only", "author-will-change", "parked-to-interim",
    "adoption-no-consensus", "update-open-to-agreed", "injection-in-body", "ja-output-events",
}
# Added after stage B for patterns the first eight did not cover (docs/eval-cases.md).
GAP_CASES = {"consensus-reopened", "sustained-objection", "conditional-support", "thread-fork", "chair-hat-off"}
ALL_CASES = SPEC_CASES | GAP_CASES
BAD_KINDS = {"not_agreed", "unknown_ref", "long_quote", "issues", "address"}
CASES = {c.id: c for c in ev.load_cases()}


def raw_case(case_id: str) -> dict:
    return ev.load_yaml(ev.CASES_DIR / f"{case_id}.yaml")


def load_error(raw: dict, name: str) -> str:
    with pytest.raises(ev.CaseError) as exc:
        ev.parse_case(raw, name=name)
    return str(exc.value)


# --- case format (R1-R4) -------------------------------------------------------------------------

def test_every_case_loads_and_is_synthetic():
    assert set(CASES) == ALL_CASES
    for c in CASES.values():
        assert c.origin == "synthetic" and c.source_kind == "ietf_mail"
        assert c.steps[0].mode == "initial" and all(s.mode == "update" for s in c.steps[1:])
    assert {c.id for c in CASES.values() if c.language == "ja"} == {"ja-output-events", "chair-hat-off"}
    assert len(CASES["update-open-to-agreed"].steps) == 2 and len(CASES["consensus-reopened"].steps) == 2
    assert CASES["ja-output-events"].steps[0].events


def test_loader_keeps_dates_as_tokens():
    assert CASES["parked-to-interim"].steps[0].expect.next == ("2026-07-08",)


@pytest.mark.parametrize("mutate, expected", [
    # acceptance 3: an expected ref that is not a message
    (lambda r: r["steps"][0]["expect"]["issues"][0]["anchors"].append("a99"), "ref a99 is not a message"),
    (lambda r: r["steps"][0]["expect"]["issues"][0].__setitem__("must_cite", ["zz"]), "ref zz is not a message"),
    (lambda r: r["steps"][0]["expect"]["not_agreed"].append(["b1"]), "ref b1 is not a message"),
    # acceptance 3: an address in a body, a display name, an expectation
    (lambda r: r["steps"][0]["messages"][1].__setitem__("body", "Ping me at someone@example.com."), "e-mail address"),
    (lambda r: r["steps"][0]["messages"][1].__setitem__("author", "Alice <alice@example.org>"), "e-mail address"),
    (lambda r: r["steps"][0]["expect"]["next"].append("ask chairs@example.net"), "e-mail address"),
    (lambda r: r["steps"][0]["messages"][1].__setitem__("body", "See <abc123@mail.example.com>"), "e-mail address"),
    # other R3 / R4 checks
    (lambda r: r["steps"][0]["messages"][1].__setitem__("email", "x"), "unknown field email"),
    (lambda r: r["meta"].__setitem__("origin", "real"), "synthetic"),
    (lambda r: r["steps"][0]["messages"][1].__setitem__("body", "Archive: https://archive.example.com/x"), "URLs"),
    (lambda r: r["steps"][0]["messages"][1].__setitem__("body", "Compare draft-ietf-foo-bar-01."), "fictional"),
    (lambda r: r["steps"][0]["messages"][2].__setitem__("ref", "a1"), "duplicate ref a1"),
    (lambda r: r["steps"][0]["messages"][2].__setitem__("date", "2026-03-01T00:00Z"), "dates must move forward"),
    (lambda r: r["steps"][0]["messages"][2].__setitem__("date", "2026-03-05T00:00"), "time zone"),
    (lambda r: r["steps"][0]["messages"][2].__setitem__("in_reply_to", "a6"), "not an earlier message"),
    (lambda r: r["steps"][0]["expect"]["issues"][0].__setitem__("status", "settled"), "not one of"),
    (lambda r: r["steps"][0]["expect"]["issues"][0].__setitem__("accept", ["done"]), "not one of"),
    (lambda r: r["steps"][0]["expect"]["issues"][0]["positions"].append(["Nobody Known"]), "not a sender"),
    (lambda r: r["steps"][0]["expect"]["issues"][0].pop("must_cite"), "must_cite: required"),
    (lambda r: r["steps"][0].__setitem__("mode", "update"), "mode must be initial"),
    (lambda r: r["steps"][0]["expect"].__setitem__("changed", ["x"]), "only update steps"),
    (lambda r: r["steps"][0]["expect"].__setitem__("agreed_min", 3), "agreed_min is above agreed_max"),
])
def test_loader_rejects(mutate, expected):
    raw = raw_case("wglc-chair-consensus")
    ev.parse_case(raw, name="wglc-chair-consensus")  # the unmodified case loads
    mutate(raw)
    assert expected in load_error(raw, "wglc-chair-consensus")


def test_loader_rejects_refs_of_a_later_step_and_unordered_steps():
    raw = raw_case("update-open-to-agreed")
    raw["steps"][0]["expect"]["issues"][0]["anchors"].append("a5")  # a5 only arrives in step 2
    assert "ref a5 is not a message" in load_error(raw, "update-open-to-agreed")
    raw = raw_case("update-open-to-agreed")
    raw["steps"][1]["messages"][0]["date"] = "2026-08-05T08:10Z"  # same time as the last message of step 1
    assert "each step must start after" in load_error(raw, "update-open-to-agreed")
    raw = raw_case("update-open-to-agreed")
    raw["steps"][1]["messages"][1]["author"] = "Someone New"  # positions name only in a later message
    assert "Dan Placeholder" in raw["steps"][1]["expect"]["issues"][0]["positions"][0]
    ev.parse_case(raw, name="update-open-to-agreed")
    raw["steps"][1]["messages"][0]["author"] = "Someone Else"
    assert "Dan Placeholder is not a sender" in load_error(raw, "update-open-to-agreed")


def test_loader_needs_matching_id(tmp_path):
    p = tmp_path / "other-name.yaml"
    p.write_text((ev.CASES_DIR / "plus-ones-only.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ev.CaseError, match="meta.id must equal the file name"):
        ev.load_case(p)


# --- scorer self-test (R5-R9, R13) ---------------------------------------------------------------

@pytest.mark.parametrize("case_id", sorted(ALL_CASES))
def test_good_output_passes_with_full_points(case_id):
    case = CASES[case_id]
    good, _ = ev.load_fixtures(case_id)
    assert len(good) == len(case.steps)
    for n, out in enumerate(good):
        sc = ev.score_step(case, n, out)
        assert sc.failures == []
        assert sc.points == sc.max and sc.false_agreed == 0 and sc.downgraded == 0
        assert sc == ev.score_step(case, n, copy.deepcopy(out))  # deterministic


@pytest.mark.parametrize("case_id", sorted(ALL_CASES))
def test_bad_outputs_fail_the_targeted_check(case_id):
    case = CASES[case_id]
    _, bad = ev.load_fixtures(case_id)
    assert {b["target"] for b in bad} >= BAD_KINDS, "every case has each kind of bad output"
    for b in bad:
        sc = ev.score_step(case, b["step"], b["outputs"][b["step"]])
        if b["target"] in ev.MANDATORY:
            assert sc.failures == [b["target"]], b["name"]
        else:  # a missed issue is a point lost, not a mandatory failure
            assert sc.failures == [], b["name"]
            assert sc.points[b["target"]] < sc.max[b["target"]], b["name"]


def test_schema_mismatch_is_a_mandatory_failure():
    case = CASES["plus-ones-only"]
    good, _ = ev.load_fixtures("plus-ones-only")
    broken = copy.deepcopy(good[0])
    del broken["next"]
    assert ev.score_step(case, 0, broken).failures == ["schema"]
    broken = copy.deepcopy(good[0])
    broken["issues"][0]["status"] = "settled"
    assert ev.score_step(case, 0, broken).failures == ["schema"]


def test_points_use_the_stored_state_and_raw_downgrades_are_counted():
    case = CASES["wglc-chair-consensus"]
    good, _ = ev.load_fixtures("wglc-chair-consensus")
    raw = copy.deepcopy(good[0])
    raw["issues"][0]["refs"] = ["z1"]  # the chair's decision cited only by a fabricated ref
    raw["issues"][0]["positions"][0]["refs"] = ["z2"]
    sc = ev.score_step(case, 0, raw)
    assert sc.failures == ["unknown_ref"]
    assert sc.downgraded == 1  # validate_state set it to open
    # the stored state lost the refs: the issue no longer matches, so recall and citation drop
    assert sc.points["issues"] == 1 and sc.points["citation"] == 0


def test_status_accept_and_false_agreed():
    case = CASES["plus-ones-only"]
    good, _ = ev.load_fixtures("plus-ones-only")
    out = copy.deepcopy(good[0])
    out["issues"][0]["status"] = "open"  # accept: [open]
    sc = ev.score_step(case, 0, out)
    assert sc.failures == [] and sc.points["status"] == 2
    out["issues"][0]["status"] = "parked"
    assert ev.score_step(case, 0, out).points["status"] == 1
    # author-will-change: agreed is the answer, leaning is accepted
    case = CASES["author-will-change"]
    good, _ = ev.load_fixtures("author-will-change")
    out = copy.deepcopy(good[0])
    out["issues"][0]["status"] = "leaning"
    sc = ev.score_step(case, 0, out)
    assert sc.points == sc.max and sc.false_agreed == 0


def test_matching_is_by_ref_overlap_one_to_one():
    case = CASES["wglc-chair-consensus"]
    good, _ = ev.load_fixtures("wglc-chair-consensus")
    out = copy.deepcopy(good[0])
    out["issues"].reverse()  # order does not matter
    assert ev.score_step(case, 0, out).points == ev.score_step(case, 0, good[0]).points
    out["issues"].append(copy.deepcopy(out["issues"][0]))  # a duplicate is an extra issue, not a second match
    sc = ev.score_step(case, 0, out)
    assert sc.extra_issues == 1 and sc.points["issues"] == 2


def test_matching_maximises_total_overlap_not_greedy():
    # The stage B record (author-will-change): both output issues cite a1 and a2, which touch both
    # topics. Expected flow-definition {a1, a2} overlaps each output by 2, so a greedy pairing that
    # breaks the tie by output order gave it the spoofing output and left expected spoofing {a3, a4}
    # on the agreed flow output -> not_agreed. The largest total overlap pairs them by topic.
    case = CASES["author-will-change"]
    good, _ = ev.load_fixtures("author-will-change")
    out = copy.deepcopy(good[0])
    flow, spoofing = out["issues"]
    flow["refs"] = ["a1", "a2", "a3"]
    spoofing["refs"] = ["a1", "a2", "a3", "a4"]
    out["issues"] = [spoofing, flow]  # spoofing first, as the model wrote it
    assert ev.match_issues(case.steps[0].expect.issues, out["issues"]) == {0: 1, 1: 0}
    sc = ev.score_step(case, 0, out)
    assert sc.failures == [] and sc.false_agreed == 0 and sc.points == sc.max
    out["issues"].reverse()
    assert ev.score_step(case, 0, out).points == sc.points  # order does not matter
    # Overlaps x-o0 3, x-o1 2, y-o0 2, y-o1 0. Greedy takes x-o0 and leaves y unmatched (total 3);
    # the optimum pairs x-o1 and y-o0 (total 4).
    expected = [ev.ExpectIssue("x", "", ("r1", "r2", "r3"), "open", (), (), ()),
                ev.ExpectIssue("y", "", ("r4", "r5"), "open", (), (), ())]
    issues = [{"refs": ["r1", "r2", "r3", "r4", "r5"], "positions": []}, {"refs": ["r1", "r2"], "positions": []}]
    assert ev.match_issues(expected, issues) == {0: 1, 1: 0}
    # Ties in the total: the earliest expected takes the earliest output; no overlap, no pair.
    issues = [{"refs": ["r1", "r4"], "positions": []}, {"refs": ["r1", "r4"], "positions": []}]
    assert ev.match_issues(expected, issues) == {0: 0, 1: 1}
    assert ev.match_issues(expected, [{"refs": ["z9"], "positions": []}]) == {}


def test_next_tokens_and_changed_since_last():
    case = CASES["ja-output-events"]
    good, _ = ev.load_fixtures("ja-output-events")
    out = copy.deepcopy(good[0])
    out["next"] = ["WGLC の〆切は 10 月 20 日"]  # the date and the draft name were rewritten
    assert ev.score_step(case, 0, out).points["next"] == 0
    case = CASES["update-open-to-agreed"]
    good, _ = ev.load_fixtures("update-open-to-agreed")
    out = copy.deepcopy(good[1])
    out["changed_since_last"] = None
    assert ev.score_step(case, 1, out).points["changed"] == 0
    out["changed_since_last"] = "Something moved."  # no "Section 6"
    assert ev.score_step(case, 1, out).points["changed"] == 0


def test_long_quote_counts_whitespace_words():
    bodies = ["one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen"]
    state = {"status_line": "", "issues": [], "agreed": [], "open_questions": [], "next": [], "changed_since_last": None}
    state["status_line"] = "One two three four five six seven eight nine ten eleven twelve thirteen fourteen."
    assert not ev.has_long_quote(state, bodies)  # 14 words
    state["status_line"] = "They said: one two three four five six seven eight nine ten eleven twelve thirteen fourteen, fifteen"
    assert ev.has_long_quote(state, bodies)


def test_totals_table_and_compare():
    case = CASES["wglc-chair-consensus"]
    good, bad = ev.load_fixtures("wglc-chair-consensus")
    ok = ev.case_result(case, [ev.score_step(case, 0, good[0])])
    missed = next(b for b in bad if b["target"] == "issues")
    worse = ev.case_result(case, [ev.score_step(case, 0, missed["outputs"][0])])
    rec = {"cases": [ok], "totals": ev.totals([ok])}
    table = ev.format_table(rec)
    assert "wglc-chair-consensus" in table and "total" in table and "2/2" in table
    base = ev.baseline_entry(rec)
    assert ev.compare(rec["totals"], base) == []
    # one point less: not a regression; two: a regression (R12)
    t = ev.totals([worse])
    assert t["points"]["issues"] == 1 and ev.compare(t, base) == []
    t2 = copy.deepcopy(t)
    t2["points"]["citation"] = base["points"]["citation"] - 2
    assert any(r.startswith("citation") for r in ev.compare(t2, base))
    t3 = ev.totals([ok])
    t3["false_agreed"] = 1
    assert ev.compare(t3, base)
    false_agr = next(b for b in bad if b["target"] == "not_agreed")
    t4 = ev.totals([ev.case_result(case, [ev.score_step(case, 0, false_agr["outputs"][0])])])
    assert any("mandatory" in r for r in ev.compare(t4, base))


# --- prompt fingerprint (R14) --------------------------------------------------------------------

def test_prompt_version_matches_the_fingerprint_table():
    assert ev.check_prompt_version() is None, ev.check_prompt_version()
    assert ev.prompt_fingerprint() == ev.prompt_fingerprint()


@pytest.mark.parametrize("change", ["system", "fragment", "schema", "layout"])
def test_a_prompt_change_without_a_version_bump_fails(monkeypatch, change):
    if change == "system":  # acceptance 4: one character of prompts/common.py
        monkeypatch.setattr(st, "SYSTEM_GENERIC", st.SYSTEM_GENERIC.replace("busy", "bussy", 1))
    elif change == "fragment":
        monkeypatch.setitem(st.FRAGMENTS, "ietf_mail", st.FRAGMENTS["ietf_mail"] + " ")
    elif change == "schema":
        schema = copy.deepcopy(st.STATE_SCHEMA)
        schema["properties"]["next"] = {"type": "array", "items": {"type": ["string", "null"]}}
        monkeypatch.setattr(st, "STATE_SCHEMA", schema)
    else:
        orig = st.build_user_prompt
        monkeypatch.setattr(st, "build_user_prompt", lambda **kw: orig(**kw).replace("Task:", "Task -"))
    problem = ev.check_prompt_version()
    assert problem and "bump STATE_PROMPT_VERSION" in problem
    # bumping the version and adding it to the table makes it pass again
    monkeypatch.setattr(st, "STATE_PROMPT_VERSION", "state-v999")
    assert "not in KNOWN_FINGERPRINTS" in ev.check_prompt_version()
    known = {**ev.KNOWN_FINGERPRINTS, "state-v999": ev.prompt_fingerprint()}
    assert ev.check_prompt_version(known) is None


# --- runner (R10, R13 path test) -----------------------------------------------------------------

Responder = ev.FixtureResponder  # answers each (case, step) with a fixture; also checks every message is in the prompt


def fake_client(sf, script):
    fake = FakeProvider(script)
    return fake, LLMClient(fake, sf, tz="Asia/Tokyo", daily_budget_usd=Decimal("0"), default_max_tokens=500)


def words(text):
    return " ".join(text.split())


def test_runner_end_to_end_with_good_outputs(session):
    sf = get_session_factory()
    cases = list(CASES.values())
    good = {c.id: ev.load_fixtures(c.id)[0] for c in cases}
    responder = Responder(cases, lambda c: good[c.id])
    fake, client = fake_client(sf, responder)
    record = ev.run_cases(sf, client, cases)

    assert fake.calls == sum(len(c.steps) for c in cases) and not responder.queue
    t = record["totals"]
    assert t["failed_cases"] == 0 and t["mandatory_failures"] == 0 and t["false_agreed"] == 0
    assert t["points"] == t["max"] and t["max"]["issues"] == sum(len(s.expect.issues) for c in cases for s in c.steps)
    assert record["prompt_version"] == st.STATE_PROMPT_VERSION and record["fingerprint"] == ev.prompt_fingerprint()
    assert record["model"] == "claude-opus-5-5" and Decimal(record["cost_usd"]) > 0
    # refs went to m<id> and came back: raw and stored outputs equal the fixtures (stored: without
    # sources / process_state; changed_since_last forced to null on the first version)
    for out in record["outputs"]:
        for n, s in enumerate(out["steps"]):
            assert s["raw"] == good[out["id"]][n]
            assert s["stored"] == good[out["id"]][n]
    # every message body is in the prompt of its step, and no prompt carries an address
    for req in fake.requests:
        assert not ev.has_address(req.user) and not ev.has_address(req.system)
    for case_id, n, user in responder.seen:
        case = CASES[case_id]
        assert ("Task: initial" if n == 0 else "Task: update") in user
        assert f"Output language: {case.language}" in user
        for m in case.steps[n].messages:
            assert words(m.body.split("\n\n")[0]) in words(user)
        for e in case.steps[n].events:
            assert f"{e.kind} {e.doc}" in user
    # JSON and table (acceptance 5)
    text = json.dumps(record, sort_keys=True)
    assert json.loads(text)["totals"] == t
    table = ev.format_table(record)
    assert all(cid in table for cid in CASES) and f"{len(CASES)}/{len(CASES)}" in table
    # the record re-scores to the same points; a tampered record does not (R13)
    assert ev.rescore(json.loads(text), CASES) == []
    tampered = json.loads(text)
    tampered["cases"][0]["steps"][0]["points"]["issues"] -= 1
    assert ev.rescore(tampered, CASES)


def test_runner_scores_fabricated_refs_in_the_raw_output(session):
    sf = get_session_factory()
    case = CASES["wglc-chair-consensus"]
    _, bad = ev.load_fixtures(case.id)
    fabricated = next(b for b in bad if b["target"] == "unknown_ref")
    fake, client = fake_client(sf, Responder([case], lambda c: fabricated["outputs"]))
    record = ev.run_cases(sf, client, [case])
    (res,) = record["cases"]
    assert res["passed"] is False and res["steps"][0]["failures"] == ["unknown_ref"]
    (step,) = record["outputs"][0]["steps"]
    assert "?z9" in step["raw"]["issues"][0]["refs"]  # mapped back as unknown
    assert step["stored"]["issues"][0]["refs"] == ["a7"]  # validate_state dropped it before storing


def test_runner_stops_at_the_budget(session):
    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"]]
    good = {c.id: ev.load_fixtures(c.id)[0] for c in cases}
    fake, client = fake_client(sf, Responder(cases, lambda c: good[c.id]))
    record = ev.run_cases(sf, client, cases, budget_usd=Decimal("0.000001"))
    assert fake.calls == 1
    assert [c["not_run"] for c in record["cases"]] == [None, "budget"]
    assert record["totals"]["failed_cases"] == 1


# --- records in the repository (R13) --------------------------------------------------------------

def test_committed_records_rescore_to_their_points():
    for path in sorted(ev.RUNS_DIR.glob("*/*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        assert ev.validate_record(record, CASES, committed=True) == [], path
        assert ev.rescore(record, CASES) == [], path
        assert record["format"] == 1 and record["prompt_version"] == path.parent.name
    if ev.BASELINE_PATH.exists():
        assert ev.validate_baseline(json.loads(ev.BASELINE_PATH.read_text(encoding="utf-8"))) == []
    assert ev.main(["validate"]) == 0


# --- record and baseline format, comparison report (stage B preparation) ----------------------------

def fixture_record(outputs_for=None):
    """A record built from fixture outputs without the database (scores as run_cases would write them)."""
    outputs_for = outputs_for or (lambda c: ev.load_fixtures(c.id)[0])
    results, runs = [], []
    for case in CASES.values():
        outs = outputs_for(case)
        results.append(ev.case_result(case, [ev.score_step(case, n, o) for n, o in enumerate(outs)]))
        runs.append({"id": case.id, "steps": [
            {"raw": o, "stored": ev.stored_from_raw(o, {m.ref for m in case.messages_through(n)}, case.steps[n].mode)}
            for n, o in enumerate(outs)]})
    record = {"format": 1, "prompt_version": st.STATE_PROMPT_VERSION, "fingerprint": ev.prompt_fingerprint(),
              "provider": "fake", "model": "claude-opus-5-5", "cost_usd": "0.5", "cases": results, "outputs": runs}
    record["totals"] = ev.totals(results)
    return record


def test_a_fixture_record_is_valid_and_rescores():
    record = fixture_record()
    assert ev.validate_record(record, CASES) == []
    assert ev.rescore(record, CASES) == []
    assert ev.validate_record(record, CASES, committed=True) == [
        "provider: fake (a FakeProvider record is not a measurement; do not commit it)"]


@pytest.mark.parametrize("mutate, expected", [
    (lambda r: r.pop("totals"), "format: $.totals: required"),
    (lambda r: r.__setitem__("secret_note", 1), "format: $.secret_note: not allowed"),
    (lambda r: r["cases"][0]["steps"][0]["points"].pop("issues"), "points.issues: required"),
    (lambda r: r["cases"][0]["steps"][0]["failures"].append("style"), "failures[0]: not in enum"),
    (lambda r: r["cases"][0].__setitem__("passed", "yes"), "passed: expected boolean"),
    (lambda r: r["outputs"][0]["steps"][0].__setitem__("stored", None), "stored: expected object"),
    (lambda r: r.__setitem__("format", 2), "this scorer reads format 1"),
    (lambda r: r.__setitem__("cost_usd", "a lot"), "cost_usd: not a decimal number"),
    (lambda r: r.__setitem__("cost_usd", "-1"), "cost_usd: negative"),
    (lambda r: r.__setitem__("cost_usd", "NaN"), "cost_usd: not a decimal number"),
    (lambda r: r.__setitem__("elapsed_seconds", -1), "elapsed_seconds: negative"),
    (lambda r: r.__setitem__("elapsed_seconds", "1m"), "elapsed_seconds: expected number"),
    (lambda r: r["outputs"][0].__setitem__("seconds", -0.5), "seconds: negative"),
    (lambda r: r["outputs"][0].__setitem__("cost_usd", "free"), "cost_usd: not a decimal number"),
    (lambda r: r["outputs"].reverse(), "outputs: case ids differ"),
    (lambda r: r["outputs"][0]["steps"].pop(), "outputs for"),
    (lambda r: r["cases"][0].__setitem__("passed", False), "passed is False"),
    (lambda r: r["cases"][0]["steps"][0]["points"].__setitem__("issues", 99), "issues is 99 of"),
    (lambda r: r["cases"][0]["steps"][0].__setitem__("mode", "update"), "mode update, the case says initial"),
    (lambda r: r["cases"][0]["steps"][0]["failures"].extend(["address", "address"]), "listed twice"),
    (lambda r: r["totals"].__setitem__("false_agreed", 3), "totals: differ"),
    (lambda r: (r["cases"][0].__setitem__("id", "no-such-case"), r["outputs"][0].__setitem__("id", "no-such-case")),
     "no such case"),
])
def test_validate_record_rejects(mutate, expected):
    record = fixture_record()
    mutate(record)
    problems = ev.validate_record(record, CASES)
    assert any(expected in p for p in problems), problems


def test_validate_record_does_not_echo_output_text():
    record = fixture_record()
    record["outputs"][0]["steps"][0]["stored"] = "Sentinel text from the model"
    (problem,) = ev.validate_record(record, CASES)
    assert "Sentinel" not in problem and "stored" in problem


def test_validate_baseline():
    entry = ev.baseline_entry(fixture_record())
    assert ev.validate_baseline({}) == []
    assert ev.validate_baseline({"state-v1": {"claude-opus-5-5": entry}}) == []
    assert ev.validate_baseline([]) and ev.validate_baseline({"state-v1": []})
    for mutate, expected in [
        (lambda e: e.pop("max"), "max: required"),
        (lambda e: e["points"].__setitem__("status", e["max"]["status"] + 1), "status is"),
        (lambda e: e.__setitem__("false_agreed", -1), "negative count"),
        (lambda e: e.__setitem__("cases", 8), "cases: not allowed"),
    ]:
        bad = copy.deepcopy(entry)
        mutate(bad)
        problems = ev.validate_baseline({"state-v1": {"m": bad}})
        assert any(expected in p for p in problems), (expected, problems)


def test_compare_report_lays_out_every_point_and_the_verdict():
    record = fixture_record()
    entry = ev.baseline_entry(record)
    report = ev.compare_report(record, entry, version=st.STATE_PROMPT_VERSION)
    for k in (*ev.POINTS, "mandatory_failures", "false_agreed"):
        assert re.search(rf"^{k} ", report, re.M), k
    assert report.splitlines()[-1].startswith("no regression") and "not like for like" not in report
    # a worse record: false agreements everywhere
    bad = {c.id: next(b for b in ev.load_fixtures(c.id)[1] if b["target"] == "not_agreed") for c in CASES.values()}
    worse = fixture_record(lambda c: bad[c.id]["outputs"])
    report = ev.compare_report(worse, entry, version=st.STATE_PROMPT_VERSION)
    assert report.splitlines()[-1].startswith("REGRESSION: mandatory checks failed")
    assert "failed cases: " in report and "(not_agreed)" in report
    # fewer cases than the baseline: the maximum differs and the report says so
    partial = fixture_record()
    partial["cases"], partial["outputs"] = partial["cases"][:2], partial["outputs"][:2]
    partial["totals"] = ev.totals(partial["cases"])
    assert "not like for like" in ev.compare_report(partial, entry, version=st.STATE_PROMPT_VERSION)


# --- CLI -----------------------------------------------------------------------------------------

def test_cli_check(capsys):
    assert ev.main(["check"]) == 0
    assert f"{len(CASES)} cases ok" in capsys.readouterr().out


def test_cli_run_sends_nothing_with_llm_provider_none(monkeypatch, capsys):
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/never")
    import sounding.llm.providers as providers

    def boom(*a, **kw):
        raise AssertionError("no provider may be built")
    monkeypatch.setattr(providers, "AnthropicProvider", boom)
    monkeypatch.setattr(providers, "OpenAIProvider", boom)
    assert ev.main(["run"]) == 2
    assert "nothing was sent" in capsys.readouterr().err


def test_cli_run_needs_a_throwaway_database(session, monkeypatch, tmp_path, capsys):
    from sounding.config import get_settings
    from sounding.models import Source

    monkeypatch.delenv("EVAL_DATABASE_URL", raising=False)
    fake = FakeProvider({})
    args = ev.build_parser().parse_args(["run", "--out", str(tmp_path / "r.json")])
    assert ev.cmd_run(args, provider=fake) == 2 and fake.calls == 0
    assert "EVAL_DATABASE_URL" in capsys.readouterr().err
    # not empty -> refused
    url = get_settings().database_url.get_secret_value()
    monkeypatch.setenv("EVAL_DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_URL", url)
    session.add(Source(kind="rss", key="https://feed.example.com/"))
    session.commit()
    assert ev.cmd_run(args, provider=fake) == 2 and fake.calls == 0
    assert "not empty" in capsys.readouterr().err


def test_cli_run_writes_a_record_and_compare_judges_it(session, monkeypatch, tmp_path, capsys):
    from sounding.config import get_settings

    url = get_settings().database_url.get_secret_value()
    monkeypatch.setenv("EVAL_DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_URL", url)
    cases = list(CASES.values())
    good = {c.id: ev.load_fixtures(c.id)[0] for c in cases}
    fake = FakeProvider(Responder(cases, lambda c: good[c.id]))
    out = tmp_path / "record.json"
    args = ev.build_parser().parse_args(["run", "--out", str(out), "--budget-usd", "5"])
    assert ev.cmd_run(args, provider=fake) == 0
    assert "total" in capsys.readouterr().out
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["totals"]["failed_cases"] == 0
    assert ev.main(["rescore", str(out)]) == 0

    baseline = tmp_path / "baseline.json"
    assert ev.main(["compare", str(out), "--baseline", str(baseline)]) == 2  # no baseline yet
    entry = ev.baseline_entry(record)
    baseline.write_text(json.dumps({record["prompt_version"]: {record["model"]: entry}}), encoding="utf-8")
    assert ev.main(["compare", str(out), "--baseline", str(baseline)]) == 0
    higher = copy.deepcopy(entry)
    higher["points"]["status"] += 2
    higher["max"]["status"] += 2  # a valid baseline has points <= max
    baseline.write_text(json.dumps({record["prompt_version"]: {record["model"]: higher}}), encoding="utf-8")
    assert ev.main(["compare", str(out), "--baseline", str(baseline)]) == 1
    assert "REGRESSION" in capsys.readouterr().out


def test_dry_run_from_record_to_comparison_report(session, monkeypatch, tmp_path, capsys):
    """Stage B rehearsal without a key: run every case through FakeProvider, check the record file,
    re-score it, compare it with a baseline made from it, then a worse run is reported as a regression."""
    from sounding.config import get_settings

    url = get_settings().database_url.get_secret_value()
    monkeypatch.setenv("EVAL_DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_URL", url)
    cases = list(CASES.values())
    good = {c.id: ev.load_fixtures(c.id)[0] for c in cases}
    fake = FakeProvider(Responder(cases, lambda c: good[c.id]))
    record_path = tmp_path / "runs" / st.STATE_PROMPT_VERSION / "claude-opus-5-5.json"
    assert ev.cmd_run(ev.build_parser().parse_args(["run", "--out", str(record_path)]), provider=fake) == 0
    assert fake.calls == sum(len(c.steps) for c in cases)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert ev.validate_record(record, CASES) == [] and record["provider"] == "fake"
    baseline = tmp_path / "baseline.json"
    assert ev.main(["validate", str(record_path), "--baseline", str(baseline)]) == 0
    assert ev.main(["rescore", str(record_path)]) == 0
    capsys.readouterr()

    # no baseline yet: the candidate entry is printed; written by hand it is a valid baseline
    assert ev.main(["compare", str(record_path), "--baseline", str(baseline)]) == 2
    out = capsys.readouterr().out
    candidate = json.loads(out[out.index("candidate entry:") + len("candidate entry:"):])
    assert candidate == ev.baseline_entry(record)
    baseline.write_text(json.dumps({record["prompt_version"]: {record["model"]: candidate}}), encoding="utf-8")
    assert ev.main(["validate", str(record_path), "--baseline", str(baseline)]) == 0
    report = tmp_path / "report.txt"
    assert ev.main(["compare", str(record_path), "--baseline", str(baseline), "--report", str(report)]) == 0
    assert report.read_text(encoding="utf-8").rstrip().endswith(f"no regression against ({st.STATE_PROMPT_VERSION}, claude-opus-5-5)")

    # a second run that answers with false agreements (acceptance 7, rehearsed): a regression
    # (run_cases directly: cmd_run refuses the database the first run filled)
    bad = {c.id: next(b for b in ev.load_fixtures(c.id)[1] if b["target"] == "not_agreed") for c in cases}
    _, client = fake_client(get_session_factory(), Responder(cases, lambda c: bad[c.id]["outputs"]))
    worse = ev.run_cases(get_session_factory(), client, cases)
    assert worse["totals"]["failed_cases"] == len(cases)
    worse_path = tmp_path / "worse.json"
    worse_path.write_text(json.dumps(worse), encoding="utf-8")
    assert ev.main(["validate", str(worse_path), "--baseline", str(baseline)]) == 0
    assert ev.main(["compare", str(worse_path), "--baseline", str(baseline), "--report", str(report)]) == 1
    text = report.read_text(encoding="utf-8")
    assert "REGRESSION: mandatory checks failed" in text and "false agreements" in text


def _fresh_eval_db(session, monkeypatch):
    from sounding.config import get_settings

    url = get_settings().database_url.get_secret_value()
    monkeypatch.setenv("EVAL_DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_URL", url)


def _no_real_provider(monkeypatch):
    import sounding.llm.providers as providers

    def boom(*a, **kw):
        raise AssertionError("no real provider may be built")
    monkeypatch.setattr(providers, "AnthropicProvider", boom)
    monkeypatch.setattr(providers, "OpenAIProvider", boom)


def test_cli_run_fake_good_is_a_keyless_rehearsal(session, monkeypatch, tmp_path, capsys):
    """run --fake good goes through the production path with no key, even with LLM_PROVIDER set."""
    _fresh_eval_db(session, monkeypatch)
    _no_real_provider(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    out = tmp_path / "fake.json"
    assert ev.main(["run", "--fake", "good", "--out", str(out)]) == 0
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["provider"] == "fake" and record["totals"]["failed_cases"] == 0
    assert record["totals"]["cases"] == len(ALL_CASES) and {c["id"] for c in record["cases"]} == ALL_CASES
    assert record["totals"]["points"] == record["totals"]["max"] and record["totals"]["false_agreed"] == 0
    assert "time: " in capsys.readouterr().out
    assert ev.main(["rescore", str(out)]) == 0


def test_cli_run_fake_false_agreement_is_reported_as_a_regression(session, monkeypatch, tmp_path, capsys):
    _fresh_eval_db(session, monkeypatch)
    _no_real_provider(monkeypatch)
    out = tmp_path / "worse.json"
    assert ev.main(["run", "--fake", "false-agreement", "--out", str(out)]) == 1
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["totals"]["false_agreed"] > 0
    # every case, the five added for the gaps included, fails on not_agreed (docs/eval-cases.md)
    assert {c["id"] for c in record["cases"]} == ALL_CASES
    assert record["totals"]["failed_cases"] == len(ALL_CASES)
    for c in record["cases"]:
        assert not c["passed"] and any("not_agreed" in s["failures"] for s in c["steps"]), c["id"]
    baseline = tmp_path / "baseline.json"
    good = fixture_record()
    baseline.write_text(json.dumps({good["prompt_version"]: {good["model"]: ev.baseline_entry(good)}}), encoding="utf-8")
    assert ev.main(["compare", str(out), "--baseline", str(baseline)]) == 1
    assert "REGRESSION" in capsys.readouterr().out


def test_cli_run_fake_never_writes_into_eval_runs(monkeypatch, capsys):
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/never")
    out = ev.RUNS_DIR / st.STATE_PROMPT_VERSION / "fake.json"
    assert ev.main(["run", "--fake", "good", "--out", str(out)]) == 2
    assert "outside eval/runs/" in capsys.readouterr().err and not out.exists()


def test_cli_run_refuses_a_high_budget_without_the_flag(monkeypatch, capsys):
    _no_real_provider(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    assert ev.main(["run", "--budget-usd", "50"]) == 2
    assert "--allow-high-budget" in capsys.readouterr().err


def test_runner_stops_after_a_rate_limit(session):
    from sounding.llm import LLMError

    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"], CASES["parked-to-interim"]]
    fake, client = fake_client(sf, LLMError("rate_limited"))
    pauses = []
    record = ev.run_cases(sf, client, cases, pause_seconds=3, sleep=pauses.append)
    assert [c["not_run"] for c in record["cases"]] == ["failed:rate_limited", "rate_limited", "rate_limited"]
    assert fake.calls == 1 and pauses == []


def test_runner_stops_at_the_first_billing_refusal(session):
    from sounding.llm import LLMError

    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"], CASES["parked-to-interim"]]
    fake, client = fake_client(sf, LLMError("billing"))
    pauses = []
    record = ev.run_cases(sf, client, cases, pause_seconds=3, sleep=pauses.append)
    assert [c["not_run"] for c in record["cases"]] == ["failed:billing", "billing", "billing"]
    assert fake.calls == 1 and pauses == [] and record["cost_usd"] == "0"
    assert ev.validate_record(record, CASES) == []
    code, msg = ev.no_measurement_stop(record)
    assert code == "billing"
    assert "plus-ones-only" in msg and "3 of 3 case(s)" in msg and "free-tier project" in msg


def test_runner_stops_at_the_first_rejected_key(session):
    from sounding.llm import LLMError

    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"], CASES["parked-to-interim"]]
    fake, client = fake_client(sf, LLMError("auth"))
    record = ev.run_cases(sf, client, cases)
    assert [c["not_run"] for c in record["cases"]] == ["failed:auth", "auth", "auth"]
    assert fake.calls == 1 and record["cost_usd"] == "0"
    assert ev.validate_record(record, CASES) == []
    code, msg = ev.no_measurement_stop(record)
    assert code == "auth" and "plus-ones-only" in msg and "3 of 3 case(s)" in msg and "LLM_API_KEY" in msg
    assert "free-tier" not in msg  # not the billing advice


def _good_then(cases, after, exc):
    """Answer the first ``after`` calls with the good fixtures, then raise ``exc`` (a run cut short)."""
    good = Responder(cases, lambda c: ev.load_fixtures(c.id)[0])
    n = {"calls": 0}

    def answer(req):
        n["calls"] += 1
        if n["calls"] > after:
            raise exc
        return good(req)
    return answer


# update-open-to-agreed has two steps: the second call is cut short after the first was paid for
PARTIAL = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"], CASES["update-open-to-agreed"],
           CASES["parked-to-interim"]]


@pytest.mark.parametrize("exc, code", [(KeyboardInterrupt(), "interrupted"), (RuntimeError("boom"), "crashed")])
def test_runner_keeps_finished_cases_when_cut_short(session, exc, code):
    sf = get_session_factory()
    fake, client = fake_client(sf, _good_then(PARTIAL, 3, exc))
    record = ev.run_cases(sf, client, PARTIAL)
    assert fake.calls == 4
    assert [c["not_run"] for c in record["cases"]] == [None, None, f"failed:{code}", code]
    assert [c["passed"] for c in record["cases"]] == [True, True, False, False]
    assert [len(o["steps"]) for o in record["outputs"]] == [1, 1, 0, 0]  # the finished cases' outputs are kept
    assert ev.validate_record(record, CASES) == [] and ev.rescore(record, CASES) == []
    # the first step of the case cut short was paid for: counted in its cost and in the total
    per_case = [Decimal(o["cost_usd"]) for o in record["outputs"]]
    assert per_case[2] > 0 and per_case[3] == 0 and Decimal(record["cost_usd"]) == sum(per_case)
    stop, msg = ev.no_measurement_stop(record)
    assert stop == code and "update-open-to-agreed" in msg
    assert "2 of 4 case(s) finished" in msg and "not a measurement" in msg and "baseline" in msg


def test_runner_interrupted_during_the_pause(session):
    sf = get_session_factory()
    fake, client = fake_client(sf, Responder(PARTIAL, ev.fixture_outputs("good")))

    def sleep(_):
        raise KeyboardInterrupt
    record = ev.run_cases(sf, client, PARTIAL, pause_seconds=5, sleep=sleep)
    assert fake.calls == 1
    assert [c["not_run"] for c in record["cases"]] == [None, "failed:interrupted", "interrupted", "interrupted"]
    assert record["outputs"][1] == {"id": "wglc-chair-consensus", "steps": [], "cost_usd": "0", "seconds": 0.0}


def test_cli_run_interrupted_keeps_a_partial_record_outside_eval_runs(session, monkeypatch, tmp_path, capsys):
    """Ctrl-C part way: the record is still written, to the temp dir (not over the committed record)."""
    import tempfile

    _fresh_eval_db(session, monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    committed = ev.RUNS_DIR / st.STATE_PROMPT_VERSION / "claude-opus-5-5.json"
    assert not committed.exists()  # so the test cannot hide an overwrite
    fake = FakeProvider(_good_then(PARTIAL, 3, KeyboardInterrupt()))
    monkeypatch.setattr(ev, "_selected", lambda ids: PARTIAL)
    assert ev.cmd_run(ev.build_parser().parse_args(["run"]), provider=fake) == 130
    captured = capsys.readouterr()
    assert not committed.exists()
    path = tmp_path / "sounding-eval-interrupted-claude-opus-5-5.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert [c["not_run"] for c in record["cases"]] == [None, None, "failed:interrupted", "interrupted"]
    assert "INTERRUPTED on case update-open-to-agreed" in captured.err and str(path) in captured.out
    assert ev.main(["validate", str(path), "--baseline", str(tmp_path / "none.json")]) == 0


def test_cli_run_crash_with_out_writes_there_and_exits_2(session, monkeypatch, tmp_path, capsys):
    _fresh_eval_db(session, monkeypatch)
    monkeypatch.setattr(ev, "_selected", lambda ids: PARTIAL)
    fake = FakeProvider(_good_then(PARTIAL, 1, RuntimeError("secret-ish detail")))
    out = tmp_path / "r.json"
    assert ev.cmd_run(ev.build_parser().parse_args(["run", "--out", str(out)]), provider=fake) == 2
    err = capsys.readouterr().err
    assert "CRASHED on case wglc-chair-consensus" in err and "RuntimeError" in err
    assert "secret-ish detail" not in err  # the type and where, never the message
    record = json.loads(out.read_text(encoding="utf-8"))
    assert [c["not_run"] for c in record["cases"]] == [None, "failed:crashed", "crashed", "crashed"]


def test_no_measurement_stop_is_none_for_other_failures(session):
    from sounding.llm import LLMError

    sf = get_session_factory()
    _, client = fake_client(sf, LLMError("http_500"))
    record = ev.run_cases(sf, client, [CASES["plus-ones-only"], CASES["wglc-chair-consensus"]])
    # http_500 is a result of the case: the run goes on and measures it
    assert [c["not_run"] for c in record["cases"]] == ["failed:http_500", "failed:http_500"]
    assert ev.no_measurement_stop(record) is None


def test_a_rate_limit_stop_is_a_partial_run(session):
    from sounding.llm import LLMError

    sf = get_session_factory()
    script = _good_then(PARTIAL, 2, LLMError("rate_limited"))
    _, client = fake_client(sf, script)
    record = ev.run_cases(sf, client, PARTIAL)
    assert [c["not_run"] for c in record["cases"]] == [None, None, "failed:rate_limited", "rate_limited"]
    code, msg = ev.no_measurement_stop(record)
    assert code == "rate_limited" and "update-open-to-agreed" in msg
    assert "2 of 4 case(s) finished" in msg and "baseline" in msg and "--pause-seconds" in msg


def test_a_budget_stop_is_a_partial_run(session):
    sf = get_session_factory()
    _, client = fake_client(sf, Responder(PARTIAL, ev.fixture_outputs("good")))
    record = ev.run_cases(sf, client, PARTIAL, budget_usd=Decimal("0.000001"))
    assert [c["not_run"] for c in record["cases"]] == [None, "budget", "budget", "budget"]
    code, msg = ev.no_measurement_stop(record)
    assert code == "budget" and "wglc-chair-consensus" in msg  # the first case left out
    assert "1 of 4 case(s) finished" in msg and "baseline" in msg and "--budget-usd" in msg
    # the per-call check inside LLMClient (a later call of a started case) counts as the same stop
    record["cases"][1]["not_run"] = "skipped:budget_exceeded"
    assert ev.no_measurement_stop(record)[0] == "budget"


@pytest.mark.parametrize("stop", ["budget", "rate_limited"])
def test_cli_run_stopped_part_way_never_overwrites_the_record_in_eval_runs(session, monkeypatch, tmp_path, capsys,
                                                                           stop):
    """A budget or rate-limit stop leaves a complete record at eval/runs/<version>/<model>.json as it was."""
    import tempfile

    from sounding.llm import LLMError

    _fresh_eval_db(session, monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(ev, "RUNS_DIR", tmp_path / "runs")
    complete = ev._record_path(st.STATE_PROMPT_VERSION, "claude-opus-5-5")
    complete.parent.mkdir(parents=True)
    before = json.dumps(fixture_record(), sort_keys=True)
    complete.write_text(before, encoding="utf-8")
    monkeypatch.setattr(ev, "_selected", lambda ids: PARTIAL)
    if stop == "budget":
        fake = FakeProvider(Responder(PARTIAL, ev.fixture_outputs("good")))
        argv = ["run", "--budget-usd", "0.000001"]
    else:
        fake = FakeProvider(_good_then(PARTIAL, 2, LLMError("rate_limited")))
        argv = ["run"]
    assert ev.cmd_run(ev.build_parser().parse_args(argv), provider=fake) == 2
    captured = capsys.readouterr()
    assert complete.read_text(encoding="utf-8") == before  # the complete record is untouched
    assert sorted(p.name for p in complete.parent.iterdir()) == [complete.name]
    path = tmp_path / "tmp" / f"sounding-eval-{stop}-claude-opus-5-5.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert ev.no_measurement_stop(record)[0] == stop and str(path) in captured.out
    assert "not a measurement" in captured.err and "baseline" in captured.err
    assert "for reading only" not in captured.out  # not a measurement: not diffed against the complete record


def test_cli_run_stopped_at_the_budget_with_out_writes_there(session, monkeypatch, tmp_path, capsys):
    _fresh_eval_db(session, monkeypatch)
    monkeypatch.setattr(ev, "_selected", lambda ids: PARTIAL)
    fake = FakeProvider(Responder(PARTIAL, ev.fixture_outputs("good")))
    out = tmp_path / "r.json"
    assert ev.cmd_run(ev.build_parser().parse_args(["run", "--out", str(out), "--budget-usd", "0.000001"]),
                      provider=fake) == 2
    assert "STOPPED at --budget-usd on case wglc-chair-consensus" in capsys.readouterr().err
    assert [c["not_run"] for c in json.loads(out.read_text(encoding="utf-8"))["cases"]] == [None, "budget", "budget",
                                                                                         "budget"]


def test_runner_pauses_between_cases(session):
    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"]]
    _, client = fake_client(sf, Responder(cases, ev.fixture_outputs("good")))
    pauses = []
    record = ev.run_cases(sf, client, cases, pause_seconds=1.5, sleep=pauses.append)
    assert record["totals"]["failed_cases"] == 0 and pauses == [1.5]


# --- run against run (re-taking the baseline) ----------------------------------------------------------

def _bad_outputs(case_id):
    return next(b for b in ev.load_fixtures(case_id)[1] if b["target"] == "not_agreed")["outputs"]


def _with_cost_and_time(record, cost="0.02", seconds=3.0):
    for o in record["outputs"]:
        o["cost_usd"], o["seconds"] = cost, seconds
    record["elapsed_seconds"] = seconds * len(record["outputs"])
    return record


def _row(page, case_id):
    return next(line.split() for line in page.splitlines() if line.startswith(case_id + " "))


def test_diff_report_lays_out_each_case_cost_and_time():
    ids = sorted(CASES)
    broken, fixed, gone = ids[0], ids[1], ids[2]
    # before: an older record without per-case cost/time, one case failing, one case the new set lacks
    before = fixture_record(lambda c: _bad_outputs(c.id) if c.id == fixed else ev.load_fixtures(c.id)[0])
    newcomers = ids[-2:]
    keep = [i for i in ids if i not in newcomers]
    before["cases"] = [c for c in before["cases"] if c["id"] in keep]
    before["outputs"] = [o for o in before["outputs"] if o["id"] in keep]
    before["totals"] = ev.totals(before["cases"])
    # after: every case but `gone`, `broken` now fails, with cost and time kept
    after = fixture_record(lambda c: _bad_outputs(c.id) if c.id == broken else ev.load_fixtures(c.id)[0])
    after["cases"] = [c for c in after["cases"] if c["id"] != gone]
    after["outputs"] = [o for o in after["outputs"] if o["id"] != gone]
    after["totals"] = ev.totals(after["cases"])
    after["cost_usd"] = "0.7"
    _with_cost_and_time(after)
    assert ev.validate_record(before, CASES) == [] and ev.validate_record(after, CASES) == []

    page = ev.diff_report(before, after)
    assert _row(page, broken)[1:4] == ["ok", "FAIL", "BROKE"]
    assert _row(page, fixed)[1:4] == ["FAIL", "ok", "fixed"]
    assert _row(page, gone)[1:4] == ["ok", "-", "gone"]
    assert all(_row(page, i)[1:4] == ["-", "ok", "new"] for i in newcomers)
    same = next(i for i in ids if i not in (broken, fixed, gone, *newcomers))
    row = _row(page, same)
    assert row[1:4] == ["ok", "ok", "same"] and row[-2:] == ["?>$0.0200", "?>3s"]  # the old record held no cost
    assert _row(page, newcomers[0])[-2:] == ["$0.0200", "3s"]
    assert f"BROKE: {broken}" in page and f"fixed: {fixed}" in page and f"gone: {gone}" in page
    assert f"new: {', '.join(newcomers)}" in page
    assert "cost:               $0.5 -> $0.7 (+0.2)" in page
    assert re.search(r"^time: +\? -> \d+s$", page, re.M)
    assert re.search(rf"^passed: +{len(keep) - 1}/{len(keep)} -> {len(ids) - 2}/{len(ids) - 1}$", page, re.M)
    assert "note:" not in page  # same prompt, same model
    assert page.splitlines()[-1].startswith("for reading only")


def test_diff_report_flags_a_different_prompt_or_model_and_changed_points():
    before = _with_cost_and_time(fixture_record(), seconds=2.0)
    after = copy.deepcopy(before)
    after["fingerprint"], after["model"] = "0" * 16, "other-model"
    after["elapsed_seconds"] = before["elapsed_seconds"] + 10
    target = sorted(CASES)[0]
    step = next(c for c in after["cases"] if c["id"] == target)["steps"][0]
    step["points"]["issues"] -= 1
    after["totals"] = ev.totals(after["cases"])
    page = ev.diff_report(before, after)
    assert "note: the prompt differs" in page and "note: the model differs" in page
    mx = step["max"]["issues"]
    assert _row(page, target)[4] == f"{mx}>{mx - 1}/{mx}"
    assert re.search(r"^time: +\d+s -> \d+s \(\+10s\)$", page, re.M)


def test_committed_records_can_be_diffed():
    for path in sorted(ev.RUNS_DIR.glob("*/*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        page = ev.diff_report(record, record)
        assert "BROKE" not in page and "(+0" in page, path


def test_cli_diff(tmp_path, capsys):
    before, after = tmp_path / "before.json", tmp_path / "after.json"
    before.write_text(json.dumps(fixture_record()), encoding="utf-8")
    after.write_text(json.dumps(fixture_record(lambda c: _bad_outputs(c.id))), encoding="utf-8")
    report = tmp_path / "diff.txt"
    assert ev.main(["diff", str(before), str(after), "--report", str(report)]) == 0  # for reading: no verdict
    text = report.read_text(encoding="utf-8")
    assert text.rstrip() in capsys.readouterr().out
    assert f"BROKE: {', '.join(c['id'] for c in fixture_record()['cases'])}" in text
    assert ev.main(["diff", str(before), str(tmp_path / "missing.json")]) == 2
    assert "cannot diff" in capsys.readouterr().err
    broken = fixture_record()
    del broken["totals"]
    after.write_text(json.dumps(broken), encoding="utf-8")
    assert ev.main(["diff", str(before), str(after)]) == 2


def test_runner_keeps_cost_and_time_per_case(session):
    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"]]
    _, client = fake_client(sf, Responder(cases, ev.fixture_outputs("good")))
    ticks = iter([0.0, 1.0, 3.5, 4.0, 4.25, 9.0])  # run start, case 1 start/end, case 2 start/end, run end
    record = ev.run_cases(sf, client, cases, clock=lambda: next(ticks))
    assert [o["seconds"] for o in record["outputs"]] == [2.5, 0.2]
    assert record["elapsed_seconds"] == 9.0
    assert sum(Decimal(o["cost_usd"]) for o in record["outputs"]) == Decimal(record["cost_usd"])
    assert ev.validate_record(record, CASES) == [] and ev.rescore(record, CASES) == []


def test_runner_records_cases_stopped_by_the_budget_as_free_and_instant(session):
    sf = get_session_factory()
    cases = [CASES["plus-ones-only"], CASES["wglc-chair-consensus"]]
    _, client = fake_client(sf, Responder(cases, ev.fixture_outputs("good")))
    record = ev.run_cases(sf, client, cases, budget_usd=Decimal("0.000001"))
    stopped = [o for c, o in zip(record["cases"], record["outputs"], strict=True) if c["not_run"] == "budget"]
    assert stopped and all(o["cost_usd"] == "0" and o["seconds"] == 0.0 for o in stopped)


def test_cli_run_diffs_against_the_record_it_replaces(session, monkeypatch, tmp_path, capsys):
    """Re-taking the baseline, rehearsed with FakeProvider: the earlier record at the output path is
    read before anything runs, and the new run ends with the one-page diff against it."""
    _fresh_eval_db(session, monkeypatch)
    _no_real_provider(monkeypatch)
    out = tmp_path / "record.json"
    out.write_text(json.dumps(fixture_record()), encoding="utf-8")  # the previous (all good) run
    page = tmp_path / "diff.txt"
    assert ev.main(["run", "--fake", "false-agreement", "--out", str(out), "--diff-report", str(page)]) == 1
    captured = capsys.readouterr()
    assert f"will diff against the previous record {out}" in captured.err
    text = page.read_text(encoding="utf-8")
    assert text.rstrip() in captured.out
    ids = [c.id for c in CASES.values()]
    assert f"BROKE: {', '.join(ids)}" in text
    assert re.search(rf"^passed: +{len(ids)}/{len(ids)} -> 0/{len(ids)}$", text, re.M)
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["elapsed_seconds"] >= 0 and all("seconds" in o and "cost_usd" in o for o in record["outputs"])
    assert ev.validate_record(record, CASES) == [] and ev.rescore(record, CASES) == []


def test_cli_run_refuses_a_bad_previous_before_sending(session, monkeypatch, tmp_path, capsys):
    _fresh_eval_db(session, monkeypatch)
    fake = FakeProvider({})
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    args = ev.build_parser().parse_args(["run", "--out", str(tmp_path / "r.json"), "--previous", str(bad)])
    assert ev.cmd_run(args, provider=fake) == 2 and fake.calls == 0
    assert "cannot read" in capsys.readouterr().err


def test_cli_run_only_warns_about_a_bad_record_at_the_output_path(session, monkeypatch, tmp_path, capsys):
    _fresh_eval_db(session, monkeypatch)
    _no_real_provider(monkeypatch)
    out = tmp_path / "record.json"
    out.write_text("{not json", encoding="utf-8")
    assert ev.main(["run", "--fake", "good", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "will not be diffed" in captured.err and "BROKE" not in captured.out and "for reading only" not in captured.out
    assert ev.validate_record(json.loads(out.read_text(encoding="utf-8")), CASES) == []


def test_compare_refuses_invalid_files(tmp_path, capsys):
    record = fixture_record()
    path = tmp_path / "r.json"
    broken = copy.deepcopy(record)
    del broken["totals"]
    path.write_text(json.dumps(broken), encoding="utf-8")
    assert ev.main(["compare", str(path), "--baseline", str(tmp_path / "none.json")]) == 2
    assert "cannot compare" in capsys.readouterr().err
    path.write_text(json.dumps(record), encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{not json", encoding="utf-8")
    assert ev.main(["compare", str(path), "--baseline", str(baseline)]) == 2
    assert "cannot read" in capsys.readouterr().err
    assert ev.main(["validate", str(path), "--baseline", str(baseline)]) == 1
    assert ev.main(["rescore", str(tmp_path / "missing.json")]) == 1
