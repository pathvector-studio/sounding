"""Stage B end to end without a key: ``evalset run`` with the real OpenAIProvider against a local mock server.

``test_evalset.py`` drives the runner with FakeProvider (no HTTP); ``test_llm.py`` pins the provider's
request and the missing-usage charge one call at a time. Here the two meet: the CLI builds the provider
from LLM_* as a real run does, the SDK talks HTTP to 127.0.0.1, and the record, the budget guard and
the comparison report come out of that. Nothing leaves the machine.
"""

import json
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import text

from sounding import evalset as ev
from sounding.db import get_engine
from sounding.evalmock import MockLLMServer
from sounding.llm import Usage, estimate_cost, pricing

CASES = ev.load_cases()
STEPS = sum(len(c.steps) for c in CASES)
MODEL = "gemini-4-hydrogen"  # no price in the table: costed at the dearest known prices, as a real Gemini run is


@pytest.fixture
def eval_env(session, monkeypatch):
    from sounding.config import get_settings

    url = get_settings().database_url.get_secret_value()
    monkeypatch.setenv("EVAL_DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_URL", url)
    for k in ("LLM_MAX_OUTPUT_TOKENS", "LLM_MODEL_CHEAP", "LLM_DAILY_BUDGET_USD"):
        monkeypatch.delenv(k, raising=False)
    pricing._warned.clear()

    def point_at(server):
        monkeypatch.setenv("LLM_PROVIDER", "openai")
        monkeypatch.setenv("LLM_API_KEY", "mock-not-a-key-0123456789")
        monkeypatch.setenv("LLM_API_BASE", server.base_url)
        monkeypatch.setenv("LLM_MODEL_MAIN", MODEL)
    return point_at


def _baseline_from(record, path):
    path.write_text(json.dumps({record["prompt_version"]: {record["model"]: ev.baseline_entry(record)}}), encoding="utf-8")


def test_full_run_with_usage_through_http_to_a_report(eval_env, tmp_path, capsys):
    out, baseline, report = tmp_path / "run.json", tmp_path / "baseline.json", tmp_path / "report.txt"
    with MockLLMServer(CASES, usage=True) as server:
        eval_env(server)
        assert ev.main(["run", "--out", str(out)]) == 0
    assert len(server.requests) == STEPS
    body = server.requests[0]
    assert set(body) == {"model", "messages", "response_format", "max_completion_tokens"}
    assert body["model"] == MODEL and body["max_completion_tokens"] == 16000

    record = json.loads(out.read_text(encoding="utf-8"))
    assert (record["provider"], record["model"]) == ("openai", MODEL)
    assert record["totals"]["failed_cases"] == 0 and record["totals"]["points"] == record["totals"]["max"]
    assert Decimal("0") < Decimal(record["cost_usd"]) < Decimal("2")
    assert ev.validate_record(record, {c.id: c for c in CASES}) == []
    assert "mock-not-a-key" not in out.read_text(encoding="utf-8")
    assert ev.main(["rescore", str(out)]) == 0

    assert ev.main(["compare", str(out), "--baseline", str(baseline)]) == 2  # first run: candidate entry
    _baseline_from(record, baseline)
    assert ev.main(["validate", str(out), "--baseline", str(baseline)]) == 0
    assert ev.main(["compare", str(out), "--baseline", str(baseline), "--report", str(report)]) == 0
    text = report.read_text(encoding="utf-8")
    assert f"provider openai, cost ${record['cost_usd']}" in text
    assert text.rstrip().endswith(f"no regression against ({record['prompt_version']}, {MODEL})")
    assert "not like for like" not in text
    printed = capsys.readouterr().out
    assert f"cost: ${record['cost_usd']}" in printed and "time: " in printed


def test_no_usage_replies_stop_the_run_at_the_budget_and_the_report_says_so(eval_env, tmp_path, capsys, caplog):
    """A server without ``usage`` (docs/eval-run.md, Gemini example): each call is charged the whole output
    limit at the dearest prices (~$0.33 at 16000 tokens), so ``--budget-usd 2`` stops before every case
    has run. The partial record is valid but not a baseline: the report flags it."""
    good, out = tmp_path / "good.json", tmp_path / "partial.json"
    baseline, report = tmp_path / "baseline.json", tmp_path / "report.txt"
    with MockLLMServer(CASES, usage=True) as server:
        eval_env(server)
        assert ev.main(["run", "--out", str(good)]) == 0
    _baseline_from(json.loads(good.read_text(encoding="utf-8")), baseline)

    with get_engine().begin() as conn:  # run refuses a used database: empty it as the session fixture does
        conn.execute(text("TRUNCATE selections, deliveries, digests, item_summaries, conversation_states, llm_calls, "
                          "job_runs, events, items, conversations, sources RESTART IDENTITY CASCADE"))

    with MockLLMServer(CASES, usage=False) as server, caplog.at_level("WARNING"):
        eval_env(server)
        assert ev.main(["run", "--out", str(out), "--budget-usd", "2"]) == 2  # partial: not a measurement
    assert "STOPPED at --budget-usd" in capsys.readouterr().err
    assert any("no usage" in r.getMessage() for r in caplog.records)
    assert "mock-not-a-key" not in caplog.text

    record = json.loads(out.read_text(encoding="utf-8"))
    sent = len(server.requests)
    assert 0 < sent < STEPS
    not_run = [c["not_run"] for c in record["cases"] if c["not_run"]]
    assert not_run and all(r in ("budget", "skipped:budget_exceeded", "failed:budget_exceeded") for r in not_run), not_run
    assert "budget" in not_run  # whole cases left out before anything was sent
    cost = Decimal(record["cost_usd"])
    per_call = estimate_cost("openai", MODEL, Usage(0, 16000))
    assert Decimal("2") <= cost < Decimal("2") + 2 * per_call  # stops at the budget; only the last call before the check overshoots it
    assert ev.validate_record(record, {c.id: c for c in CASES}) == []

    assert ev.main(["compare", str(out), "--baseline", str(baseline), "--report", str(report)]) == 1
    written = report.read_text(encoding="utf-8")
    assert "not like for like" in written and "failed cases: " in written and "(budget)" in written
    capsys.readouterr()


def test_no_usage_run_completes_with_the_documented_budget(eval_env, tmp_path):
    """docs/eval-run.md recommends --budget-usd 6 --allow-high-budget for a server that may omit usage:
    with 13 cases (15 calls) the upper bound is about $5.2, past the $5 allowed without the flag. If more
    cases push it near 6, the documented command and this test change together."""
    per_call = estimate_cost("openai", MODEL, Usage(0, 16000))
    assert STEPS * per_call < Decimal("6") - per_call  # at least one call of headroom
    out = tmp_path / "run.json"
    with MockLLMServer(CASES, usage=False) as server:
        eval_env(server)
        assert ev.main(["run", "--out", str(out), "--budget-usd", "6", "--allow-high-budget"]) == 0
    assert len(server.requests) == STEPS
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["totals"]["failed_cases"] == 0 and Decimal(record["cost_usd"]) < Decimal("6")


GEMINI_402 = (402, [{"error": {"code": 402, "message": "Your prepayment credits are depleted.", "status": "PAYMENT_REQUIRED"}}])


def test_a_billing_refusal_stops_the_run_at_once_and_says_why(eval_env, tmp_path, capsys, monkeypatch):
    """2026-12-31: every request of a Gemini run got HTTP 402 (prepaid credits used up) and each case was
    recorded as an ordinary failure. Now the first 402 stops the run, nothing else is sent, the record
    stays out of eval/runs/ and the exit status is 2 (no measurement), with the reason spelled out."""
    monkeypatch.setattr(ev.tempfile, "gettempdir", lambda: str(tmp_path))
    before = sorted(ev.RUNS_DIR.rglob("*.json"))
    with MockLLMServer(CASES, usage=True, fail=GEMINI_402) as server:
        eval_env(server)
        assert ev.main(["run"]) == 2
    assert len(server.requests) == 1  # 402 is not retried, and no further case is tried
    assert sorted(ev.RUNS_DIR.rglob("*.json")) == before

    err = capsys.readouterr().err
    assert "STOPPED" in err and "billing" in err and "free-tier project" in err
    assert f"{len(CASES)} of {len(CASES)} case(s)" in err
    assert "prepayment credits are depleted" not in err  # the provider's message is matched, never printed
    (path,) = tmp_path.glob("sounding-eval-billing-*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["cost_usd"] == "0"
    assert record["cases"][0]["not_run"] == "failed:billing"
    assert {c["not_run"] for c in record["cases"][1:]} == {"billing"}
    assert ev.validate_record(record, {c.id: c for c in CASES}) == []


def test_a_billing_refusal_mid_run_keeps_what_ran(eval_env, tmp_path, capsys):
    out = tmp_path / "partial.json"
    first = CASES[0]
    with MockLLMServer(CASES, usage=True, fail=GEMINI_402, fail_after=len(first.steps)) as server:
        eval_env(server)
        assert ev.main(["run", "--out", str(out)]) == 2
    assert len(server.requests) == len(first.steps) + 1
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["cases"][0]["passed"] and record["cases"][1]["not_run"] == "failed:billing"
    assert Decimal(record["cost_usd"]) > 0
    assert f"case {CASES[1].id}" in capsys.readouterr().err


# The shapes a rejected key comes back in. Gemini answers a bad key with 400 INVALID_ARGUMENT and the
# reason API_KEY_INVALID (not 401); OpenAI with 401 invalid_api_key; a key without access with 403.
GEMINI_BAD_KEY = (400, [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                   "status": "INVALID_ARGUMENT",
                                   "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                                "reason": "API_KEY_INVALID", "domain": "googleapis.com"}]}}])
OPENAI_401 = (401, {"error": {"message": "Incorrect API key provided.", "type": "invalid_request_error",
                              "code": "invalid_api_key"}})
DENIED_403 = (403, [{"error": {"code": 403, "message": "Permission denied.", "status": "PERMISSION_DENIED"}}])


@pytest.mark.parametrize("fail", [GEMINI_BAD_KEY, OPENAI_401, DENIED_403], ids=["gemini-400", "openai-401", "403"])
def test_a_rejected_key_stops_the_run_at_once_and_says_why(eval_env, tmp_path, capsys, monkeypatch, fail):
    """Right after swapping the key in eval.env, a mistyped or revoked key must not be sent 13 times, be
    recorded as 13 ordinary case failures over the committed record, or be confused with billing."""
    monkeypatch.setattr(ev.tempfile, "gettempdir", lambda: str(tmp_path))
    before = {p: p.read_bytes() for p in ev.RUNS_DIR.rglob("*.json")}
    with MockLLMServer(CASES, usage=True, fail=fail) as server:
        eval_env(server)
        assert ev.main(["run"]) == 2
    assert len(server.requests) == 1  # not retried, and no further case is tried
    assert {p: p.read_bytes() for p in ev.RUNS_DIR.rglob("*.json")} == before

    err = capsys.readouterr().err
    assert "STOPPED" in err and "rejected the API key" in err and "LLM_API_KEY" in err
    assert "refused the request for billing" not in err and "free-tier project" not in err
    assert f"{len(CASES)} of {len(CASES)} case(s)" in err
    assert "not valid" not in err and "Incorrect API key" not in err  # matched, never printed
    (path,) = tmp_path.glob("sounding-eval-auth-*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["cost_usd"] == "0"
    assert record["cases"][0]["not_run"] == "failed:auth"
    assert {c["not_run"] for c in record["cases"][1:]} == {"auth"}
    assert ev.validate_record(record, {c.id: c for c in CASES}) == []


def test_an_ordinary_400_is_not_taken_for_a_bad_key(eval_env, tmp_path, capsys):
    """A field the compatible layer does not accept (docs/eval-run.md) stays http_400 and does not stop the run."""
    out = tmp_path / "run.json"
    bad_field = (400, [{"error": {"code": 400, "message": "Invalid JSON payload received. Unknown name \"x\".",
                                  "status": "INVALID_ARGUMENT"}}])
    with MockLLMServer(CASES, usage=True, fail=bad_field) as server:
        eval_env(server)
        assert ev.main(["run", "--out", str(out)]) == 1
    assert len(server.requests) == len(CASES)  # each case tries its first step
    record = json.loads(out.read_text(encoding="utf-8"))
    assert {c["not_run"] for c in record["cases"]} == {"failed:http_400"}
    assert "STOPPED" not in capsys.readouterr().err


def test_mock_server_refuses_requests_past_the_cases():
    with MockLLMServer(CASES[:1], usage=True) as server:
        r = httpx2.post(server.base_url + "/chat/completions",
                        json={"model": "m", "messages": [{"role": "user", "content": "no refs"}]})
        assert r.status_code == 500
        assert httpx2.post(server.base_url + "/other", json={}).status_code == 404
