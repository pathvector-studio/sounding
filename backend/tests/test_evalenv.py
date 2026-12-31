"""evalset check-env: an eval env file is checked without a model call and without showing values.

Every key here is a made-up dummy; nothing is sent (no provider is built, no socket is opened).
"""

from __future__ import annotations

import socket
from decimal import Decimal
from pathlib import Path

import pytest

from sounding import evalset as ev
from sounding.evalenv import Report, check_env_file, parse_env_file

DUMMY = "AIzaDUMMY-not-a-real-key"  # shaped like a Google AI Studio key; never sent
GEMINI = (
    "LLM_PROVIDER=openai\n"
    f"LLM_API_KEY={DUMMY}\n"
    "LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai/\n"
    "LLM_MODEL_MAIN=gemini-4-hydrogen\n"
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("check-env must not open a connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    for key in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_API_BASE", "LLM_MODEL_MAIN", "LLM_MODEL_CHEAP",
                "LLM_MAX_OUTPUT_TOKENS", "LLM_DAILY_BUDGET_USD"):
        monkeypatch.delenv(key, raising=False)


def write(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    p = tmp_path / "eval.env"
    p.write_bytes(text.encode("utf-8"))
    p.chmod(mode)
    return p


def run(capsys, path: Path, *extra: str) -> tuple[int, str]:
    code = ev.main(["check-env", "--env-file", str(path), *extra])
    out = capsys.readouterr()
    return code, out.out + out.err


def check(path: Path, budget: str = "6", high: bool = True, calls: int = 15) -> Report:
    return check_env_file(path, budget_usd=Decimal(budget), allow_high_budget=high,
                          max_budget_usd=ev.MAX_BUDGET_USD, calls=calls, environ={})


def fails(report: Report) -> list[str]:
    return [t for level, t in report.lines if level == "FAIL"]


def warns(report: Report) -> list[str]:
    return [t for level, t in report.lines if level == "warn"]


def test_gemini_example_is_ok_and_the_key_is_never_printed(tmp_path, capsys):
    code, out = run(capsys, write(tmp_path, GEMINI), "--budget-usd", "6", "--allow-high-budget")
    assert code == 0, out
    assert DUMMY not in out and DUMMY[:12] not in out
    assert "LLM_API_KEY: set" in out and "value not shown" in out
    assert "LLM_PROVIDER: openai" in out and "gemini-4-hydrogen" in out
    assert "generativelanguage.googleapis.com" in out
    assert "15 calls" in out  # the 13 cases, two of them in two steps
    assert "env: ok" in out and "nothing was sent" in out


def test_the_docs_template_with_an_empty_or_placeholder_key_fails(tmp_path):
    empty = GEMINI.replace(f"LLM_API_KEY={DUMMY}", "LLM_API_KEY=")
    assert any("LLM_API_KEY: empty" in t for t in fails(check(write(tmp_path, empty))))
    for placeholder in ("change-me", "'<Google AI Studio のキー>'"):
        r = check(write(tmp_path, GEMINI.replace(DUMMY, placeholder)))
        assert any("LLM_API_KEY" in t for t in fails(r)), r.lines
    missing = "".join(line + "\n" for line in GEMINI.splitlines() if not line.startswith("LLM_API_KEY"))
    assert any("LLM_API_KEY: missing" in t for t in fails(check(write(tmp_path, missing))))


@pytest.mark.parametrize("line, why", [
    (f"LLM_API_KEY= {DUMMY}", "space before or after"),
    (f"LLM_API_KEY={DUMMY} ", "space before or after"),
    (f"LLM_API_KEY=\"{DUMMY}", "unbalanced"),
    (f"LLM_API_KEY={DUMMY} # comment-xyz", "shell character"),
    (f"LLM_API_KEY=\"$HOME{DUMMY}\"", "inside double quotes"),
    (f"LLM_API_KEY={DUMMY}　", "space before or after"),
])
def test_a_key_the_shell_would_not_read_as_written_fails_without_showing_it(tmp_path, capsys, line, why):
    path = write(tmp_path, GEMINI.replace(f"LLM_API_KEY={DUMMY}", line))
    code, out = run(capsys, path, "--budget-usd", "6", "--allow-high-budget")
    assert code == 1
    assert why in out
    assert DUMMY not in out
    assert "comment-xyz" not in out


def test_quoted_key_is_read_like_the_shell(tmp_path):
    for q in ("'", '"'):
        r = check(write(tmp_path, GEMINI.replace(DUMMY, f"{q}{DUMMY}{q}")))
        assert not fails(r), r.lines


def test_crlf_bom_garbage_and_duplicates_fail(tmp_path, capsys):
    assert any("Windows line endings" in t for t in fails(check(write(tmp_path, GEMINI.replace("\n", "\r\n")))))
    assert any("byte order mark" in t for t in fails(check(write(tmp_path, "﻿" + GEMINI))))
    code, out = run(capsys, write(tmp_path, GEMINI + f"{DUMMY}\n"))
    assert code == 1 and "line 5: not KEY=VALUE" in out and DUMMY not in out
    assert any("appears again" in t for t in fails(check(write(tmp_path, GEMINI + f"LLM_API_KEY={DUMMY}\n"))))


def test_comments_and_export_are_fine(tmp_path):
    text = "# Gemini free tier\n\n" + GEMINI.replace("LLM_PROVIDER", "export LLM_PROVIDER")
    assert not fails(check(write(tmp_path, text)))


def test_readable_by_others_fails(tmp_path):
    assert any("chmod 600" in t for t in fails(check(write(tmp_path, GEMINI, mode=0o644))))


def test_required_keys(tmp_path):
    none = GEMINI.replace("LLM_PROVIDER=openai", "LLM_PROVIDER=none")
    assert any("LLM_PROVIDER: none" in t for t in fails(check(write(tmp_path, none))))
    typo = GEMINI.replace("LLM_PROVIDER=openai", "LLM_PROVIDER=gemini")
    assert any("not one of" in t for t in fails(check(write(tmp_path, typo))))
    no_model = GEMINI.replace("LLM_MODEL_MAIN=gemini-4-hydrogen\n", "")
    assert any("LLM_MODEL_MAIN: required" in t for t in fails(check(write(tmp_path, no_model))))
    anthropic = "LLM_PROVIDER=anthropic\nLLM_API_KEY=sk-ant-dummy\n"
    r = check(write(tmp_path, anthropic), budget="2", high=False)
    assert not fails(r), r.lines
    assert any("Anthropic default claude-opus-5-5" in t for _, t in r.lines)


def test_api_base_shape(tmp_path):
    wrong_path = GEMINI.replace("/v1beta/openai/", "/v1beta/")
    assert any("not /v1beta/openai/" in t for t in fails(check(write(tmp_path, wrong_path))))
    plain = GEMINI.replace("https://generativelanguage", "http://generativelanguage")
    assert any("unencrypted" in t for t in fails(check(write(tmp_path, plain))))
    mock = GEMINI.replace("https://generativelanguage.googleapis.com/v1beta/openai/", "http://127.0.0.1:8765/v1")
    assert not fails(check(write(tmp_path, mock)))


def test_key_shape_is_a_warning_only(tmp_path):
    r = check(write(tmp_path, GEMINI.replace(DUMMY, "mock-not-a-key")))
    assert not fails(r)
    assert any("AIza" in t for t in warns(r))


def test_budget_guard_matches_run(tmp_path, capsys):
    path = write(tmp_path, GEMINI)
    code, out = run(capsys, path, "--budget-usd", "6")
    assert code == 1 and "--allow-high-budget" in out
    code, out = run(capsys, path, "--budget-usd", "0")
    assert code == 1 and "must be above 0" in out
    # The unknown-model estimate: 16000 output tokens at the highest output price ($20/M) = $0.32 a call.
    r = check(path, budget="2", high=False)
    assert not fails(r)
    [budget] = [t for t in warns(r) if t.startswith("--budget-usd 2")]
    assert "$0.32" in budget and "at most 6 calls fit" in budget and "not_run: budget" in budget
    assert any("no price for gemini-4-hydrogen" in t for t in warns(r))
    r = check(path, budget="6")
    assert any(level == "ok" and t.startswith("--budget-usd 6") and "$4.80" in t for level, t in r.lines)
    lower = GEMINI + "LLM_MAX_OUTPUT_TOKENS=4000\n"
    r = check(write(tmp_path, lower), budget="2", high=False)
    assert any(level == "ok" and "$0.08" in t for level, t in r.lines), r.lines


def test_case_option_changes_the_call_count(tmp_path, capsys):
    case = ev.load_cases()[0]
    code, out = run(capsys, write(tmp_path, GEMINI), "--case", case.id)
    assert code == 0 and f"{len(case.steps)} calls" in out


def test_cheap_model_is_required_only_when_a_case_is_chunked(tmp_path):
    path = write(tmp_path, GEMINI)
    assert not fails(check(path))  # the committed cases are short: one main-tier call per step
    r = check_env_file(path, budget_usd=Decimal("6"), allow_high_budget=True, max_budget_usd=ev.MAX_BUDGET_USD,
                       calls=15, chunked=True, environ={})
    assert any(t.startswith("LLM_MODEL_CHEAP: required") for t in fails(r))
    r = check_env_file(write(tmp_path, GEMINI + "LLM_MODEL_CHEAP=gemini-4-lite\n"), budget_usd=Decimal("6"),
                       allow_high_budget=True, max_budget_usd=ev.MAX_BUDGET_USD, calls=15, chunked=True, environ={})
    assert not fails(r)


def test_shell_values_that_would_ride_along_are_named(tmp_path):
    r = check_env_file(write(tmp_path, GEMINI), budget_usd=Decimal("6"), allow_high_budget=True,
                       max_budget_usd=ev.MAX_BUDGET_USD, calls=15, environ={"LLM_MODEL_CHEAP": "x"})
    assert any(t.startswith("LLM_MODEL_CHEAP: set in this shell") for t in warns(r))


def test_unreadable_file(tmp_path, capsys):
    code, out = run(capsys, tmp_path / "missing.env")
    assert code == 2 and "cannot read" in out


def test_parse_keeps_no_value_in_the_report():
    r = Report()
    values = parse_env_file(GEMINI + "OTHER=secret-ish\n", r)
    assert values["LLM_API_KEY"] == DUMMY
    assert all(DUMMY not in t and "secret-ish" not in t for _, t in r.lines)
    assert any(t.startswith("OTHER: not used") for _, t in r.lines)
