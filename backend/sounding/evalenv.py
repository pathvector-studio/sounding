"""Check an eval env file before a real run, without calling a model (``evalset check-env``).

Reads the file as text (never sources it, never builds a provider, opens no connection) and reports,
per line and per key, whether ``scripts/eval-run.sh --env-file`` would read what was meant, whether
the required keys for ``run`` are there, and what the budget guard would do. Values are never printed:
the key only as "set" / "empty" / "placeholder" plus the shape problem, if any. LLM_PROVIDER,
LLM_MODEL_* and the host of LLM_API_BASE are not secrets and are shown so the run's target is visible.

Steps and the meaning of each line: ``docs/eval-run.md``.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from sounding.config import is_set
from sounding.llm.pricing import PRICES
from sounding.llm.providers import ANTHROPIC_DEFAULT_MODELS, GEMINI_HOST

PROVIDERS = ("anthropic", "openai")
KNOWN_KEYS = frozenset({
    "LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL_MAIN", "LLM_MODEL_CHEAP", "LLM_API_BASE",
    "LLM_MAX_OUTPUT_TOKENS", "LLM_DAILY_BUDGET_USD",
})
DEFAULT_MAX_OUTPUT_TOKENS = 16000  # Settings.llm_max_output_tokens
_LINE = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)")
_SHELL_SPECIAL = re.compile(r"[\s'\"`$\\;&|<>()#]")  # a bare value with these is not read as written


@dataclass
class Report:
    lines: list[tuple[str, str]] = field(default_factory=list)  # (level, text); level: ok | warn | FAIL
    bad_keys: set[str] = field(default_factory=set)  # lines already reported as not read as written

    def add(self, level: str, text: str) -> None:
        self.lines.append((level, text))

    @property
    def failed(self) -> bool:
        return any(level == "FAIL" for level, _ in self.lines)

    def render(self) -> str:
        return "\n".join(f"{level:<4} {text}" for level, text in self.lines)


def _unquote(raw: str) -> tuple[str | None, str | None]:
    """The value the shell would see for a plain ``KEY=raw`` line, or (None, problem)."""
    if raw[:1] in ("'", '"'):
        q = raw[0]
        if len(raw) < 2 or raw[-1] != q or q in raw[1:-1]:
            return None, "unbalanced or extra quotes"
        inner = raw[1:-1]
        if q == '"' and re.search(r"[`$\\]", inner):
            return None, "$, ` or \\ inside double quotes (the shell would expand it)"
        return inner, None
    if raw != raw.strip():
        return None, "space before or after the value (the shell would run the rest as a command)"
    if _SHELL_SPECIAL.search(raw):
        return None, "space, quote or shell character in the value (not read as written)"
    return raw, None


def parse_env_file(text: str, report: Report) -> dict[str, str]:
    """Plain ``KEY=VALUE`` lines as the shell would read them; problems go to ``report`` without values."""
    values: dict[str, str] = {}
    if text.startswith("﻿"):
        report.add("FAIL", "the file starts with a byte order mark: save it as UTF-8 without BOM")
        text = text[1:]
    if "\r" in text:
        report.add("FAIL", "Windows line endings (CR): every value would end in an invisible CR")
        text = text.replace("\r", "")
    n = 0
    for i, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _LINE.fullmatch(line)
        if not m:
            report.add("FAIL", f"line {i}: not KEY=VALUE (content not shown)")
            continue
        key, raw = m.group(1), m.group(2)
        n += 1
        if key != key.upper():
            report.add("warn", f"line {i}: {key} is not upper case (settings are read case-insensitively)")
            key = key.upper()
        value, problem = _unquote(raw)
        if problem:
            report.add("FAIL", f"line {i}: {key}: {problem}")
            report.bad_keys.add(key)
            value = ""
        if not value.isascii():
            report.add("FAIL", f"line {i}: {key}: non-ASCII characters in the value (a full-width space or quote?)")
        if key in values:
            report.add("FAIL", f"line {i}: {key} appears again (the last one wins; keep one)")
        values[key] = value
    report.add("ok" if n else "FAIL", f"format: {n} KEY=VALUE lines")
    for key in sorted(set(values) - KNOWN_KEYS):
        report.add("warn", f"{key}: not used by the eval run (only LLM_* keys belong in this file)")
    return values


def _check_permissions(path: Path, report: Report) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        report.add("FAIL", f"permissions {mode:o}: others can read the key; chmod 600 the file")
    else:
        report.add("ok", f"permissions {mode:o}")


def _check_key(value: str | None, provider: str, base_host: str, report: Report) -> None:
    if value is None:
        report.add("FAIL", "LLM_API_KEY: missing")
        return
    if not value.strip():
        report.add("FAIL", "LLM_API_KEY: empty (paste the key after LLM_API_KEY= in an editor)")
        return
    if not is_set(value) or (value.startswith("<") and value.endswith(">")):
        report.add("FAIL", "LLM_API_KEY: still the placeholder from the example")
        return
    report.add("ok", f"LLM_API_KEY: set, {len(value)} characters (value not shown)")
    if provider == "openai" and base_host == GEMINI_HOST and not value.startswith("AIza"):
        report.add("warn", "LLM_API_KEY: does not start like a Google AI Studio key (AIza...); "
                           "check that the whole key was pasted")
    if provider == "anthropic" and not value.startswith("sk-ant-"):
        report.add("warn", "LLM_API_KEY: does not start like an Anthropic key (sk-ant-...)")


def _check_base(value: str, provider: str, report: Report) -> str:
    """Report LLM_API_BASE and return its host ('' when unset or unusable)."""
    if not value:
        if provider == "openai":
            report.add("ok", "LLM_API_BASE: not set (api.openai.com)")
        return ""
    if provider == "anthropic":
        report.add("warn", "LLM_API_BASE: ignored with LLM_PROVIDER=anthropic")
        return ""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        report.add("FAIL", "LLM_API_BASE: not an http(s) URL")
        return ""
    host = parts.hostname
    if parts.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        report.add("FAIL", f"LLM_API_BASE: plain http to {host} would send the key unencrypted")
        return host
    if host == GEMINI_HOST:
        path = parts.path.rstrip("/")
        if path != "/v1beta/openai":
            report.add("FAIL", "LLM_API_BASE: Gemini host but the path is not /v1beta/openai/ "
                               "(the OpenAI-compatible endpoint)")
        else:
            report.add("ok", f"LLM_API_BASE: {host} (Gemini OpenAI-compatible endpoint; sends max_tokens)")
    else:
        report.add("ok", f"LLM_API_BASE: {host}")
    return host


def _check_model(values: dict[str, str], provider: str, chunked: bool, report: Report) -> str | None:
    main = values.get("LLM_MODEL_MAIN", "")
    if not is_set(main):
        if provider == "anthropic":
            main = ANTHROPIC_DEFAULT_MODELS["main"]
            report.add("ok", f"LLM_MODEL_MAIN: not set (Anthropic default {main})")
        else:
            report.add("FAIL", "LLM_MODEL_MAIN: required with LLM_PROVIDER=openai (every case would be config_error)")
            return None
    else:
        report.add("ok", f"LLM_MODEL_MAIN: {main}")
    if chunked and provider == "openai" and not is_set(values.get("LLM_MODEL_CHEAP", "")):
        report.add("FAIL", "LLM_MODEL_CHEAP: required: a selected case is long enough to be split into chunks "
                           "(the first chunks use the cheap tier; they would fail with config_error)")
    return main


def _max_output_tokens(values: dict[str, str], report: Report) -> int | None:
    raw = values.get("LLM_MAX_OUTPUT_TOKENS", "")
    if not raw:
        return DEFAULT_MAX_OUTPUT_TOKENS
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n <= 0:
        report.add("FAIL", "LLM_MAX_OUTPUT_TOKENS: not a positive integer")
        return None
    report.add("ok", f"LLM_MAX_OUTPUT_TOKENS: {n}")
    return n


def check_budget(
    *, budget_usd: Decimal, allow_high_budget: bool, max_budget_usd: Decimal, calls: int,
    provider: str, model: str | None, max_tokens: int | None, report: Report,
) -> None:
    """The guards ``run`` applies to --budget-usd, and how far the budget goes without server usage."""
    if budget_usd <= 0:
        report.add("FAIL", "--budget-usd must be above 0")
        return
    if budget_usd > max_budget_usd and not allow_high_budget:
        report.add("FAIL", f"--budget-usd {budget_usd} is above {max_budget_usd}: run would refuse it "
                           "without --allow-high-budget")
        return
    if model is None or max_tokens is None or provider not in PROVIDERS:
        report.add("ok", f"--budget-usd {budget_usd} (no estimate: fix the lines above first)")
        return
    known = PRICES.get(model)
    if known is None:
        report.add("warn", f"price: no price for {model}; costs are estimated at the highest known prices "
                           "(a free tier is over-counted, never free)")
    # The same rule as pricing.price_for, without its log line (the warning above says it once).
    pool = [p for p in PRICES.values() if p.provider == provider] or list(PRICES.values())
    output_price = known.output if known else max(p.output for p in pool)
    per_call = (Decimal(max_tokens) * output_price / Decimal(1_000_000)).quantize(Decimal("0.01"))
    worst = per_call * calls
    fit = int(budget_usd / per_call) if per_call > 0 else calls
    text = (f"--budget-usd {budget_usd}: {calls} calls; if the server returns no usage, each counts at least "
            f"${per_call} (output limit alone), at least ${worst} in all")
    if fit < calls:
        report.add("warn", text + f"; at most {fit} calls fit, the rest would be not_run: budget "
                                  "(raise --budget-usd or lower LLM_MAX_OUTPUT_TOKENS)")
    else:
        report.add("ok", text)


def check_env_file(
    path: Path, *, budget_usd: Decimal, allow_high_budget: bool, max_budget_usd: Decimal, calls: int,
    chunked: bool = False, environ: dict[str, str] | None = None,
) -> Report:
    """``calls``: model calls the selected cases make; ``chunked``: one of them is split (needs the cheap tier)."""
    report = Report()
    text = path.read_bytes().decode("utf-8")  # not read_text: it would turn CRLF into LF and hide it
    _check_permissions(path, report)
    values = parse_env_file(text, report)

    provider = values.get("LLM_PROVIDER", "").strip().lower()
    if provider in PROVIDERS:
        report.add("ok", f"LLM_PROVIDER: {provider}")
    elif provider in ("", "none"):
        report.add("FAIL", "LLM_PROVIDER: none or unset (eval-run.sh would stop with nothing to send)")
    else:
        report.add("FAIL", f"LLM_PROVIDER: not one of {', '.join(PROVIDERS)}")

    base_host = _check_base(values.get("LLM_API_BASE", ""), provider, report)
    if "LLM_API_KEY" not in report.bad_keys:  # already reported with its line
        _check_key(values.get("LLM_API_KEY"), provider, base_host, report)
    model = _check_model(values, provider, chunked, report) if provider in PROVIDERS else None
    max_tokens = _max_output_tokens(values, report)
    if "LLM_DAILY_BUDGET_USD" in values:
        report.add("warn", "LLM_DAILY_BUDGET_USD: not used by the eval run (--budget-usd is the limit)")
    check_budget(budget_usd=budget_usd, allow_high_budget=allow_high_budget, max_budget_usd=max_budget_usd,
                 calls=calls, provider=provider, model=model, max_tokens=max_tokens, report=report)

    env = os.environ if environ is None else environ
    for key in sorted(KNOWN_KEYS - set(values)):
        if env.get(key):  # eval-run.sh sources the file over this shell: these would come along
            report.add("warn", f"{key}: set in this shell but not in the file; the run would use the shell's value")
    return report
