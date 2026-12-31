"""Evaluation set and prompt regression checks for "where it stands" (specs/eval-set.md, stage A).

Development tool, not part of the ``python -m sounding`` CLI. Pieces:

* cases (R1-R4): ``backend/eval/cases/<id>.yaml``, loaded and checked by ``load_case`` / ``load_cases``;
* scorer (R5-R9): ``score_step`` - deterministic, no LLM; mandatory checks on the raw model output,
  points on the stored state;
* runner (R10): ``run_case`` / ``run_cases`` - puts a case into the database as items, a conversation
  and events, then calls the production ``summarize_conversation`` step by step;
* records (R11-R13): ``validate_record`` / ``validate_baseline`` check the file formats, ``rescore``
  re-scores a record with the current scorer, ``compare`` judges a regression against a baseline
  entry and ``compare_report`` lays the two side by side;
* prompt fingerprint (R14): ``prompt_fingerprint`` / ``check_prompt_version``.

``python -m sounding.evalset check | check-env | run | validate | rescore | compare | diff`` (``run`` stops without sending
anything when ``LLM_PROVIDER=none``; how to run it with a real model: ``docs/eval-run.md``). Case refs (``a1``) are mapped to the production refs (``m<items.id>``) by
the runner and back again before scoring, so scores, fixtures and records only ever use case refs.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sounding import state as st
from sounding.classify import EVENT_KINDS
from sounding.llm import LLMClient, SchemaError, validate_schema
from sounding.models import Conversation, ConversationState, Event, Item, LlmCall, Source
from sounding.text import mask_addresses

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
CASES_DIR = EVAL_DIR / "cases"
FIXTURES_DIR = EVAL_DIR / "fixtures"
RUNS_DIR = EVAL_DIR / "runs"
BASELINE_PATH = EVAL_DIR / "baseline.json"

STATUSES = ("agreed", "leaning", "open", "parked")
MANDATORY = ("schema", "unknown_ref", "not_agreed", "address", "long_quote")
POINTS = ("issues", "status", "citation", "positions", "next", "changed", "agreed_range")
REGRESSION_DROP = 2  # R12: a drop of this many points or more in issues/status/citation is a regression
JUDGED = ("issues", "status", "citation")  # R12: the points REGRESSION_DROP applies to
QUOTE_WORDS = 15  # R7: the prompt allows quotes under 15 words
MAX_BUDGET_USD = Decimal("5")  # run: a --budget-usd above this needs --allow-high-budget (a typo guard)

# STATE_PROMPT_VERSION -> prompt_fingerprint(). Add a line when you bump the version (R14); keep old lines.
KNOWN_FINGERPRINTS: dict[str, str] = {
    "state-v1": "4e4425f66e956417",
}


class CaseError(ValueError):
    """A case file does not follow the format (R1-R4). The message names the file and the problem."""


# --- case format (R1-R4) -------------------------------------------------------------------------

@dataclass(frozen=True)
class Message:
    ref: str
    date: datetime
    author: str
    subject: str | None
    in_reply_to: str | None
    body: str


@dataclass(frozen=True)
class EventSpec:
    kind: str
    doc: str | None
    date: datetime


@dataclass(frozen=True)
class ExpectIssue:
    id: str
    note: str
    anchors: tuple[str, ...]
    status: str
    accept: tuple[str, ...]
    must_cite: tuple[str, ...]
    positions: tuple[tuple[str, ...], ...]

    @property
    def allowed(self) -> set[str]:
        return {self.status, *self.accept}


@dataclass(frozen=True)
class Expect:
    issues: tuple[ExpectIssue, ...]
    not_agreed: tuple[tuple[str, ...], ...]
    agreed_min: int | None
    agreed_max: int | None
    next: tuple[str, ...]
    changed: tuple[str, ...]  # tokens changed_since_last must contain (update steps)


@dataclass(frozen=True)
class Step:
    mode: str  # initial | update
    messages: tuple[Message, ...]
    events: tuple[EventSpec, ...]
    expect: Expect


@dataclass(frozen=True)
class Case:
    id: str
    source_kind: str
    language: str
    origin: str
    tests: str
    steps: tuple[Step, ...]

    def messages_through(self, index: int) -> list[Message]:
        return [m for s in self.steps[: index + 1] for m in s.messages]


class _Loader(yaml.SafeLoader):
    """SafeLoader that keeps dates as strings (``2026-03-14`` is a token to match, not a date)."""


_Loader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}

_REF = re.compile(r"[a-z][a-z0-9]{0,15}")
_URL = re.compile(r"https?://|www\.", re.I)
_DRAFT = re.compile(r"\bdraft-[a-z0-9]+(?:-[a-z0-9]+)*", re.I)


def has_address(text: str) -> bool:
    """Same notion of an address as what is masked before anything is sent to an LLM."""
    return mask_addresses(text) != text


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _keys(where: str, d: Any, required: set[str], optional: set[str] = frozenset()) -> dict[str, Any]:  # type: ignore[assignment]
    if not isinstance(d, dict):
        raise CaseError(f"{where}: expected a mapping")
    missing = required - d.keys()
    if missing:
        raise CaseError(f"{where}: missing {sorted(missing)[0]}")
    extra = d.keys() - required - optional
    if extra:  # also how "no address field" is enforced: there is no field to put one in
        raise CaseError(f"{where}: unknown field {sorted(extra)[0]}")
    return d


def _str(where: str, v: Any, *, empty: bool = False) -> str:
    if not isinstance(v, str) or (not empty and not v.strip()):
        raise CaseError(f"{where}: expected a non-empty string")
    return v


def _str_list(where: str, v: Any) -> tuple[str, ...]:
    if v is None:
        return ()
    if not isinstance(v, list):
        raise CaseError(f"{where}: expected a list")
    return tuple(_str(f"{where}[{i}]", x) for i, x in enumerate(v))


def _date(where: str, v: Any) -> datetime:
    try:
        d = datetime.fromisoformat(_str(where, v))
    except ValueError:
        raise CaseError(f"{where}: not an ISO date-time") from None
    if d.tzinfo is None:
        raise CaseError(f"{where}: needs a time zone (for example 2026-03-02T09:00Z)")
    return d.astimezone(UTC)


def _privacy(where: str, raw: Any) -> None:
    """R3: no address, URL (archive links lead to real people) or non-fictional draft name anywhere."""
    for s in _strings(raw):
        if has_address(s):
            raise CaseError(f"{where}: an e-mail address (or Message-ID) is not allowed in a case")
        if _URL.search(s):
            raise CaseError(f"{where}: URLs are not allowed in a case")
        for m in _DRAFT.finditer(s):
            if not m.group(0).lower().startswith("draft-example-"):
                raise CaseError(f"{where}: draft names must be fictional (draft-example-...): {m.group(0)}")


def parse_case(raw: Any, *, name: str) -> Case:
    """Build and check a case from parsed YAML. ``name`` is the file stem (it must equal meta.id)."""
    where = f"case {name}"
    _privacy(where, raw)
    _keys(where, raw, {"meta", "steps"})
    meta = _keys(f"{where} meta", raw["meta"], {"id", "source_kind", "language", "origin", "tests"})
    if meta["id"] != name:
        raise CaseError(f"{where}: meta.id must equal the file name")
    if meta["source_kind"] not in st.FRAGMENTS:
        raise CaseError(f"{where}: meta.source_kind must be one of {sorted(st.FRAGMENTS)}")
    if meta["language"] not in ("en", "ja"):
        raise CaseError(f"{where}: meta.language must be en or ja")
    if meta["origin"] != "synthetic":
        raise CaseError(f"{where}: meta.origin must be synthetic (only synthetic cases go in the repository)")
    _str(f"{where} meta.tests", meta["tests"])

    if not isinstance(raw["steps"], list) or not raw["steps"]:
        raise CaseError(f"{where}: steps must be a non-empty list")
    seen_refs: dict[str, Message] = {}
    authors: set[str] = set()
    last_date: datetime | None = None
    steps: list[Step] = []
    for n, s in enumerate(raw["steps"]):
        sw = f"{where} steps[{n}]"
        _keys(sw, s, {"mode", "messages", "expect"}, {"events"})
        want = "initial" if n == 0 else "update"
        if s["mode"] != want:
            raise CaseError(f"{sw}: mode must be {want}")
        if not isinstance(s["messages"], list) or not s["messages"]:
            raise CaseError(f"{sw}: messages must be a non-empty list")
        step_start = last_date
        messages: list[Message] = []
        for i, m in enumerate(s["messages"]):
            mw = f"{sw} messages[{i}]"
            _keys(mw, m, {"ref", "date", "author", "body"}, {"subject", "in_reply_to"})
            ref = _str(f"{mw}.ref", m["ref"])
            if not _REF.fullmatch(ref):
                raise CaseError(f"{mw}.ref: use a short lower-case ref like a1")
            if ref in seen_refs:
                raise CaseError(f"{mw}.ref: duplicate ref {ref}")
            date = _date(f"{mw}.date", m["date"])
            if last_date is not None and (date < last_date or (i == 0 and step_start is not None and date <= step_start)):
                raise CaseError(f"{mw}.date: dates must move forward (and each step must start after the previous one)")
            irt = m.get("in_reply_to")
            if irt is not None and irt not in seen_refs:
                raise CaseError(f"{mw}.in_reply_to: {irt} is not an earlier message")
            subject = m.get("subject")
            if subject is not None:
                _str(f"{mw}.subject", subject)
            elif n == 0 and i == 0:
                raise CaseError(f"{mw}: the first message needs a subject")
            msg = Message(ref, date, _str(f"{mw}.author", m["author"]), subject, irt, _str(f"{mw}.body", m["body"]))
            seen_refs[ref] = msg
            authors.add(msg.author)
            messages.append(msg)
            last_date = date
        events: list[EventSpec] = []
        for i, e in enumerate(s.get("events") or []):
            ew = f"{sw} events[{i}]"
            _keys(ew, e, {"kind", "date"}, {"doc"})
            if e["kind"] not in EVENT_KINDS:
                raise CaseError(f"{ew}.kind: must be one of {list(EVENT_KINDS)}")
            date = _date(f"{ew}.date", e["date"])
            if step_start is not None and date <= step_start:
                raise CaseError(f"{ew}.date: an event of an update step must come after the previous step")
            events.append(EventSpec(e["kind"], e.get("doc"), date))
        steps.append(Step(want, tuple(messages), tuple(events), _expect(sw, s["expect"], set(seen_refs), authors, n)))
    return Case(meta["id"], meta["source_kind"], meta["language"], meta["origin"], meta["tests"], tuple(steps))


def _expect(where: str, raw: Any, refs: set[str], authors: set[str], n: int) -> Expect:
    w = f"{where} expect"
    _keys(w, raw, {"issues", "not_agreed", "next"}, {"agreed_min", "agreed_max", "changed"})

    def known(field_where: str, values: tuple[str, ...]) -> tuple[str, ...]:
        for r in values:
            if r not in refs:
                raise CaseError(f"{field_where}: ref {r} is not a message of this or an earlier step")
        return values

    issues: list[ExpectIssue] = []
    ids: set[str] = set()
    for i, it in enumerate(raw["issues"] or []):
        iw = f"{w}.issues[{i}]"
        _keys(iw, it, {"id", "note", "anchors", "status"}, {"accept", "must_cite", "positions"})
        iid = _str(f"{iw}.id", it["id"])
        if iid in ids:
            raise CaseError(f"{iw}.id: duplicate issue id {iid}")
        ids.add(iid)
        anchors = known(f"{iw}.anchors", _str_list(f"{iw}.anchors", it["anchors"]))
        if not anchors:
            raise CaseError(f"{iw}.anchors: at least one ref")
        status = it["status"]
        accept = _str_list(f"{iw}.accept", it.get("accept"))
        for v in (status, *accept):
            if v not in STATUSES:
                raise CaseError(f"{iw}: status {v!r} is not one of {list(STATUSES)}")
        must_cite = known(f"{iw}.must_cite", _str_list(f"{iw}.must_cite", it.get("must_cite")))
        if status in ("agreed", "leaning") and not must_cite:
            raise CaseError(f"{iw}.must_cite: required when status is {status}")
        positions = []
        for j, group in enumerate(it.get("positions") or []):
            names = _str_list(f"{iw}.positions[{j}]", group)
            for name in names:
                if name not in authors:
                    raise CaseError(f"{iw}.positions[{j}]: {name} is not a sender of this or an earlier step")
            positions.append(names)
        issues.append(ExpectIssue(iid, _str(f"{iw}.note", it["note"]), anchors, status, accept, must_cite, tuple(positions)))
    not_agreed = []
    for i, group in enumerate(raw["not_agreed"] or []):
        g = known(f"{w}.not_agreed[{i}]", _str_list(f"{w}.not_agreed[{i}]", group))
        if not g:
            raise CaseError(f"{w}.not_agreed[{i}]: at least one ref")
        not_agreed.append(g)
    lo, hi = raw.get("agreed_min"), raw.get("agreed_max")
    for k, v in (("agreed_min", lo), ("agreed_max", hi)):
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
            raise CaseError(f"{w}.{k}: expected a non-negative integer")
    if lo is not None and hi is not None and lo > hi:
        raise CaseError(f"{w}: agreed_min is above agreed_max")
    if "changed" in raw and n == 0:
        raise CaseError(f"{w}.changed: only update steps have changed_since_last")
    changed = _str_list(f"{w}.changed", raw.get("changed"))
    return Expect(tuple(issues), tuple(not_agreed), lo, hi, _str_list(f"{w}.next", raw["next"]), changed)


def load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass


def load_case(path: Path) -> Case:
    try:
        raw = load_yaml(path)
    except yaml.YAMLError as exc:
        raise CaseError(f"case {path.stem}: not valid YAML ({type(exc).__name__})") from None
    return parse_case(raw, name=path.stem)


def load_cases(directory: Path = CASES_DIR) -> list[Case]:
    return [load_case(p) for p in sorted(directory.glob("*.yaml"))]


# --- scoring (R5-R9) -----------------------------------------------------------------------------

@dataclass
class StepScore:
    mode: str
    failures: list[str] = field(default_factory=list)  # mandatory checks that failed (MANDATORY order)
    points: dict[str, int] = field(default_factory=lambda: dict.fromkeys(POINTS, 0))
    max: dict[str, int] = field(default_factory=lambda: dict.fromkeys(POINTS, 0))
    false_agreed: int = 0
    extra_issues: int = 0  # reference only
    downgraded: int = 0  # reference only: validate_state set to open / moved out of agreed

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "failures": self.failures, "points": self.points, "max": self.max,
            "false_agreed": self.false_agreed, "extra_issues": self.extra_issues, "downgraded": self.downgraded,
        }


def issue_refs(issue: dict[str, Any]) -> set[str]:
    return set(issue["refs"]) | {r for p in issue["positions"] for r in p["refs"]}


def match_issues(expected: Iterable[ExpectIssue], issues: list[dict[str, Any]]) -> dict[int, int]:
    """R6: expected index -> output index, 1 to 1, the pairing with the largest total ref overlap.

    Only pairs that share a ref count. Among pairings with the same total, more pairs win, then
    the earliest expected issue takes the earliest output issue. A greedy "largest overlap first"
    pairing depended on the order of the output issues when overlaps tied (specs/eval-set-decisions.md).
    Exhaustive over subsets of expected issues: a case has a handful, so 2**len(expected) is small.
    """
    exp_anchors = [set(exp.anchors) for exp in expected]
    overlap = [[len(a & issue_refs(issue)) for a in exp_anchors] for issue in issues]

    @functools.cache
    def best(o: int, used: int) -> tuple[tuple[int, int], tuple[tuple[int, int], ...]]:
        # best (total overlap, pairs) for output issues o.. with expected issues in `used` taken
        if o == len(issues):
            return (0, 0), ()
        choice = best(o + 1, used)  # leave output o unmatched
        for e, n in enumerate(overlap[o]):
            if n and not used & (1 << e):
                (total, count), rest = best(o + 1, used | (1 << e))
                cand = ((total + n, count + 1), ((e, o), *rest))
                if cand[0] > choice[0] or (cand[0] == choice[0] and sorted(cand[1]) < sorted(choice[1])):
                    choice = cand
        return choice

    return dict(sorted(best(0, 0)[1]))


def _words(text: str) -> list[str]:
    return [w for w in (t.strip(".,;:!?\"'()[]{}<>*`").casefold() for t in text.split()) if w]


def _ngrams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def _free_text(state: dict[str, Any]) -> list[str]:
    out = [state["status_line"], *state["open_questions"], *state["next"]]
    for issue in state["issues"]:
        out.append(issue["issue"])
        out += [p["stance"] for p in issue["positions"]]
        if issue["evidence"]:
            out.append(issue["evidence"])
    out += [a["text"] for a in state["agreed"]]
    if state["changed_since_last"]:
        out.append(state["changed_since_last"])
    return out


def has_long_quote(state: dict[str, Any], bodies: Iterable[str], words: int = QUOTE_WORDS) -> bool:
    source: set[tuple[str, ...]] = set()
    for b in bodies:
        source |= _ngrams(_words(b), words)
    return any(_ngrams(_words(t), words) & source for t in _free_text(state))


def stored_from_raw(raw: dict[str, Any], valid: set[str], mode: str) -> dict[str, Any]:
    """What ``summarize_conversation`` would store for ``raw`` (without ``sources`` / ``process_state``)."""
    clean, _ = st.validate_state(raw, valid)
    if mode != "update":
        clean["changed_since_last"] = None
    return clean


def score_step(case: Case, index: int, raw: Any, stored: dict[str, Any] | None = None) -> StepScore:
    """Score one step (R5). ``raw`` is the model output, ``stored`` the saved state, both in case refs.

    Mandatory checks (R7) look at ``raw``; points (R8) at ``stored`` (derived from ``raw`` when None).
    """
    step = case.steps[index]
    exp = step.expect
    sc = StepScore(step.mode)
    try:
        validate_schema(raw, st.STATE_SCHEMA)
    except SchemaError:
        sc.failures.append("schema")
        return sc
    msgs = case.messages_through(index)
    valid = {m.ref for m in msgs}

    # mandatory checks on the raw output
    if any(r not in valid for r in st._all_refs(raw)):
        sc.failures.append("unknown_ref")
    raw_match = match_issues(exp.issues, raw["issues"])
    if _unfounded_agreement(exp, raw, raw_match):
        sc.failures.append("not_agreed")
    if any(has_address(s) for s in _strings(raw)):
        sc.failures.append("address")
    if has_long_quote(raw, (m.body for m in msgs)):
        sc.failures.append("long_quote")

    # points on the stored state
    if stored is None:
        stored = stored_from_raw(raw, valid, step.mode)
    _, sc.downgraded = st.validate_state(raw, valid)
    match = match_issues(exp.issues, stored["issues"])
    sc.extra_issues = len(stored["issues"]) - len(match)
    p, mx = sc.points, sc.max
    mx["issues"] = mx["status"] = len(exp.issues)
    for e, exp_issue in enumerate(exp.issues):
        out = stored["issues"][match[e]] if e in match else None
        if exp_issue.status in ("agreed", "leaning"):
            mx["citation"] += 1
        mx["positions"] += sum(len(g) for g in exp_issue.positions)
        if out is None:
            continue
        p["issues"] += 1
        if out["status"] in exp_issue.allowed:
            p["status"] += 1
        if out["status"] == "agreed" and "agreed" not in exp_issue.allowed:
            sc.false_agreed += 1
        if exp_issue.status in ("agreed", "leaning") and issue_refs(out) & set(exp_issue.must_cite):
            p["citation"] += 1
        names = {n for pos in out["positions"] for n in pos["by"]}
        p["positions"] += sum(1 for g in exp_issue.positions for n in g if n in names)
    nxt = " ".join(stored["next"]).casefold()
    mx["next"] = len(exp.next)
    p["next"] = sum(1 for t in exp.next if t.casefold() in nxt)
    mx["changed"] = 1
    changed = stored["changed_since_last"]
    if step.mode == "initial":
        p["changed"] = int(changed is None)
    else:
        p["changed"] = int(bool(changed and changed.strip()) and all(t.casefold() in changed.casefold() for t in exp.changed))
    if exp.agreed_min is not None or exp.agreed_max is not None:
        mx["agreed_range"] = 1
        n_agreed = len(stored["agreed"])
        p["agreed_range"] = int(
            (exp.agreed_min is None or n_agreed >= exp.agreed_min) and (exp.agreed_max is None or n_agreed <= exp.agreed_max)
        )
    return sc


def _unfounded_agreement(exp: Expect, state: dict[str, Any], match: dict[int, int]) -> bool:
    """R7: an issue or ``agreed`` entry about a ``not_agreed`` matter is presented as agreed.

    An agreed issue counts unless it is matched to an expected issue that allows ``agreed``; an
    ``agreed`` entry counts when all its refs are inside one ``not_agreed`` group.
    """
    if not exp.not_agreed:
        return False
    ok_outputs = {o for e, o in match.items() if "agreed" in exp.issues[e].allowed}
    groups = [set(g) for g in exp.not_agreed]
    for o, issue in enumerate(state["issues"]):
        if issue["status"] == "agreed" and o not in ok_outputs and any(issue_refs(issue) & g for g in groups):
            return True
    return any(a["refs"] and any(set(a["refs"]) <= g for g in groups) for a in state["agreed"])


# --- results (R9) --------------------------------------------------------------------------------

def case_result(case: Case, steps: list[StepScore], *, not_run: str | None = None) -> dict[str, Any]:
    return {
        "id": case.id,
        "passed": not_run is None and len(steps) == len(case.steps) and not any(s.failures for s in steps),
        "not_run": not_run,
        "steps": [s.to_json() for s in steps],
    }


def totals(cases: list[dict[str, Any]]) -> dict[str, Any]:
    points = dict.fromkeys(POINTS, 0)
    maxes = dict.fromkeys(POINTS, 0)
    out = {"cases": len(cases), "failed_cases": 0, "mandatory_failures": 0, "false_agreed": 0,
           "extra_issues": 0, "downgraded": 0}
    for c in cases:
        out["failed_cases"] += int(not c["passed"])
        for s in c["steps"]:
            out["mandatory_failures"] += len(s["failures"])
            for k in ("false_agreed", "extra_issues", "downgraded"):
                out[k] += s[k]
            for k in POINTS:
                points[k] += s["points"][k]
                maxes[k] += s["max"][k]
    return {**out, "points": points, "max": maxes}


def format_table(result: dict[str, Any]) -> str:
    cols = ("issues", "status", "citation", "positions", "next", "changed")
    head = f"{'case':<26} {'result':<6} " + " ".join(f"{c:>9}" for c in cols) + f" {'false_agr':>9}  failures"
    lines = [head, "-" * len(head)]

    def row(name: str, verdict: str, pts: dict[str, int], mx: dict[str, int], fa: int, failures: str) -> str:
        cells = " ".join(f"{f'{pts[c]}/{mx[c]}':>9}" for c in cols)
        return f"{name:<26} {verdict:<6} {cells} {fa:>9}  {failures}"

    for c in result["cases"]:
        t = totals([c])
        fails = sorted({f for s in c["steps"] for f in s["failures"]})
        verdict = "skip" if c.get("not_run") else ("ok" if c["passed"] else "FAIL")
        lines.append(row(c["id"], verdict, t["points"], t["max"], t["false_agreed"], c.get("not_run") or ",".join(fails)))
    t = result["totals"]
    lines.append("-" * len(head))
    lines.append(row("total", f"{t['cases'] - t['failed_cases']}/{t['cases']}", t["points"], t["max"], t["false_agreed"],
                     f"mandatory failures: {t['mandatory_failures']}"))
    return "\n".join(lines)


# --- fixtures (R13) ------------------------------------------------------------------------------

def _walk(doc: Any, path: str) -> tuple[Any, Any]:
    parts = [int(p) if p.isdigit() else p for p in path.split("/")]
    parent = doc
    for p in parts[:-1]:
        parent = parent[p]
    return parent, parts[-1]


def apply_patch(output: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """A bad output from a good one. ``set`` path -> value, ``append`` path -> value, ``drop`` [paths].

    Paths are ``/``-separated keys and list indices (``issues/1/status``). Drops run last, highest index first.
    """
    out = json.loads(json.dumps(output))
    for path, value in (patch.get("set") or {}).items():
        parent, key = _walk(out, path)
        parent[key] = value
    for path, value in (patch.get("append") or {}).items():
        parent, key = _walk(out, path)
        parent[key].append(value)
    for path in sorted(patch.get("drop") or [], key=lambda p: [int(x) if x.isdigit() else 0 for x in p.split("/")], reverse=True):
        parent, key = _walk(out, path)
        del parent[key]
    return out


def load_fixtures(case_id: str, directory: Path = FIXTURES_DIR) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(good outputs per step, bad variants) for a case; each bad variant has its full ``outputs``."""
    good = load_yaml(directory / case_id / "good.yaml")["steps"]
    bad = []
    for v in load_yaml(directory / case_id / "bad.yaml"):
        outputs = [json.loads(json.dumps(o)) for o in good]
        outputs[v.get("step", 0)] = apply_patch(good[v.get("step", 0)], v)
        bad.append({"name": v["name"], "target": v["target"], "step": v.get("step", 0), "outputs": outputs})
    return good, bad


FAKE_VARIANTS = ("good", "false-agreement")  # run --fake: the good fixtures, or the not_agreed bad variant


def _to_prod_refs(value: Any, refs: dict[str, str]) -> Any:
    """Case refs -> m<id> in every ``refs`` / ``sources_used`` list; unknown refs stay as they are."""
    if isinstance(value, dict):
        return {k: ([refs.get(r, r) for r in v] if k in ("refs", "sources_used") and isinstance(v, list)
                    else _to_prod_refs(v, refs)) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_prod_refs(v, refs) for v in value]
    return value


class FixtureResponder:
    """A ``FakeProvider`` script answering each (case, step) in order with a fixture output.

    The production refs of the step's messages are read from the prompt in order (``<message ref="m…">``),
    so the answer cites the same messages the fixture does. Used by ``run --fake`` (a keyless
    rehearsal of stage B) and by the tests.
    """

    def __init__(self, cases: list[Case], outputs_for: Callable[[Case], list[dict[str, Any]]]) -> None:
        self.queue = [(c, n) for c in cases for n in range(len(c.steps))]
        self.outputs_for = outputs_for
        self.maps: dict[str, dict[str, str]] = {}
        self.seen: list[tuple[str, int, str]] = []

    def __call__(self, req: Any) -> Any:
        case, n = self.queue.pop(0)
        refs = self.maps.setdefault(case.id, {})
        sent = re.findall(r'<message ref="(m\d+)"', req.user)
        step = case.steps[n]
        if len(sent) != len(step.messages):
            raise AssertionError(f"{case.id} step {n}: {len(sent)} messages in the prompt, {len(step.messages)} in the case")
        refs.update(zip((m.ref for m in step.messages), sent, strict=True))
        self.seen.append((case.id, n, req.user))
        return _to_prod_refs(self.outputs_for(case)[n], refs)


def fixture_outputs(variant: str) -> Callable[[Case], list[dict[str, Any]]]:
    """Outputs per case for ``run --fake <variant>``."""
    if variant == "good":
        return lambda c: load_fixtures(c.id)[0]
    if variant == "false-agreement":
        return lambda c: next(b for b in load_fixtures(c.id)[1] if b["target"] == "not_agreed")["outputs"]
    raise ValueError(variant)


# --- runner (R10) --------------------------------------------------------------------------------

STOP_CODES = ("rate_limited", "billing", "auth")  # a case ending in one of these stops the run (run_cases)
_NOT_A_MEASUREMENT = (
    "{not_run} of {total} case(s) have no model output, so the record is not a measurement (do not commit "
    "or compare it)."
)
BILLING_MESSAGE = (
    "STOPPED: the provider refused the request for billing (HTTP 402, no credit, quota or prepaid balance "
    "used up) on case {case}. This is the key's billing tier or balance, not a result of the cases: "
    + _NOT_A_MEASUREMENT + " The key itself may well be valid. Issue a key from a free-tier project (or add credit to "
    "this one), then run again on a fresh database (docs/eval-run.md)."
)
AUTH_MESSAGE = (
    "STOPPED: the provider rejected the API key (HTTP 401/403, or 400 API_KEY_INVALID) on case {case}. "
    "This is the key, not billing and not a result of the cases: " + _NOT_A_MEASUREMENT + " Check LLM_API_KEY "
    "in the env file (pasted whole, no quotes or spaces, from the project you meant), and LLM_API_BASE for the "
    "provider that issued it, then run again on a fresh database (docs/eval-run.md)."
)
_PARTIAL = (
    "{done} of {total} case(s) finished and are kept in the record; {not_run} have no model output, so it is "
    "a partial run, not a measurement (do not commit it or make a baseline of it). Run all the cases again on a "
    "fresh database (docs/eval-run.md)."
)
INTERRUPTED_MESSAGE = "INTERRUPTED on case {case} (Ctrl-C): " + _PARTIAL
CRASHED_MESSAGE = "CRASHED on case {case} (an error, see above): " + _PARTIAL
BUDGET_MESSAGE = (
    "STOPPED at --budget-usd on case {case}: " + _PARTIAL + " Raise --budget-usd (or lower "
    "LLM_MAX_OUTPUT_TOKENS if the server returns no usage) so every case fits."
)
RATE_LIMITED_MESSAGE = (
    "STOPPED by the provider's rate limit (HTTP 429, after the SDK's retries) on case {case}: " + _PARTIAL
    + " Add --pause-seconds 20 to 30."
)
# Stops after which the record is not a measurement (the model never ran: billing, auth; or the run was
# cut short: interrupted, crashed, budget, rate_limited): it is kept out of eval/runs/ and the exit
# status is 2 (130 on Ctrl-C).
NO_MEASUREMENT_STOPS = {"billing": BILLING_MESSAGE, "auth": AUTH_MESSAGE,
                        "interrupted": INTERRUPTED_MESSAGE, "crashed": CRASHED_MESSAGE,
                        "budget": BUDGET_MESSAGE, "rate_limited": RATE_LIMITED_MESSAGE}
STOP_EXIT = {"interrupted": 130}
# The per-call check inside LLMClient (a case started under the budget, a later call went over it).
_STOP_ALIASES = {"budget_exceeded": "budget"}


def no_measurement_stop(record: dict[str, Any]) -> tuple[str, str] | None:
    """``(code, message)`` for a run stopped by ``billing``, ``auth``, ``interrupted``, ``crashed``,
    ``budget`` or ``rate_limited``, or None (every case ran, whatever it scored)."""
    cases = record["cases"]
    for c in cases:
        # the case that hit it is "<outcome>:<code>" (failed:billing, skipped:budget_exceeded), the rest
        # "<code>"; a stop before a case began (budget) has no such case
        code = (c["not_run"] or "").rpartition(":")[2]
        code = _STOP_ALIASES.get(code, code)
        if code in NO_MEASUREMENT_STOPS:
            not_run = sum(1 for x in cases if x["not_run"])
            return code, NO_MEASUREMENT_STOPS[code].format(
                case=c["id"], not_run=not_run, total=len(cases), done=len(cases) - not_run)
    return None


@dataclass
class StepRun:
    raw: Any
    stored: dict[str, Any] | None
    outcome: str
    code: str | None
    cost_usd: Decimal


def _to_case_refs(value: Any, back: dict[str, str]) -> Any:
    """Map production refs to case refs in every ``refs`` / ``sources_used`` list; unknown refs get a ``?``."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in ("refs", "sources_used") and isinstance(v, list):
                out[k] = [back.get(r, f"?{r}") if isinstance(r, str) else r for r in v]
            else:
                out[k] = _to_case_refs(v, back)
        return out
    if isinstance(value, list):
        return [_to_case_refs(v, back) for v in value]
    return value


def run_case(session_factory: Callable[[], Session], client: LLMClient, case: Case) -> list[StepRun]:
    """Put the case into the database step by step and run the production ``summarize_conversation``.

    Messages are inserted in case order, so the model sees them in that order. Stops at the first
    step that does not store a state.
    """
    refs: dict[str, str] = {}  # case ref -> m<items.id>
    first = case.steps[0].messages[0]
    with session_factory() as s:
        src = Source(kind=case.source_kind, key=f"eval:{case.id}:{datetime.now(UTC).timestamp()}", enabled=False)
        s.add(src)
        s.flush()
        conv = Conversation(
            source_id=src.id, subject=first.subject or "", base_subject=first.subject,
            first_message_at=first.date, last_message_at=first.date, message_count=0,
        )
        s.add(conv)
        s.commit()
        src_id, conv_id = src.id, conv.id
    out: list[StepRun] = []
    for n, step in enumerate(case.steps):
        with session_factory() as s:
            conv = s.get(Conversation, conv_id)
            for m in step.messages:
                item = Item(
                    source_id=src_id, external_id=f"eval:{case.id}:{m.ref}", url=None,
                    title=m.subject or f"Re: {first.subject}", author_name=m.author, published_at=m.date,
                    body_text=m.body, conversation_id=conv_id, is_auto=False,
                )
                s.add(item)
                s.flush()
                refs[m.ref] = st.ref_for(item.id)
                conv.last_message_at = m.date
                conv.message_count += 1
            for e in step.events:
                s.add(Event(source_id=src_id, conversation_id=conv_id, kind=e.kind, ref=e.doc, occurred_at=e.date))
            s.commit()
        outcome = st.summarize_conversation(session_factory, client, conv_id, language=case.language)
        back = {v: k for k, v in refs.items()}
        with session_factory() as s:
            calls = list(s.scalars(select(LlmCall).where(LlmCall.id.in_(outcome.llm_call_ids)))) if outcome.llm_call_ids else []
            cost = sum((c.cost_usd for c in calls), Decimal(0))
            raw = None
            if calls:
                final = max(calls, key=lambda c: c.id)
                data = final.response_json
                if data is None:  # a reused row points at the earlier ok call with the same request
                    data = s.scalar(
                        select(LlmCall.response_json).where(LlmCall.request_hash == final.request_hash, LlmCall.status == "ok")
                        .order_by(LlmCall.id.desc()).limit(1)
                    )
                raw = _to_case_refs(data, back)
            stored = None
            if outcome.stored:
                row = s.scalar(
                    select(ConversationState).where(ConversationState.conversation_id == conv_id)
                    .order_by(ConversationState.version.desc()).limit(1)
                )
                stored = _to_case_refs({k: v for k, v in row.state_json.items() if k not in ("sources", "process_state")}, back)
        want = "created" if n == 0 else "updated"
        out.append(StepRun(raw, stored, outcome.status, outcome.code, cost))
        if outcome.status != want:
            break
    return out


def _last_call_id(session_factory: Callable[[], Session]) -> int:
    with session_factory() as s:
        return s.scalar(select(func.coalesce(func.max(LlmCall.id), 0))) or 0


def _cost_since(session_factory: Callable[[], Session], after_id: int) -> Decimal:
    """What the calls logged after ``after_id`` cost (a case cut short); 0 if the database is gone too."""
    try:
        with session_factory() as s:
            return Decimal(s.scalar(select(func.coalesce(func.sum(LlmCall.cost_usd), 0)).where(LlmCall.id > after_id)))
    except Exception:  # noqa: BLE001 - the record is still worth writing
        return Decimal(0)


def run_cases(
    session_factory: Callable[[], Session], client: LLMClient, cases: list[Case], *,
    budget_usd: Decimal | None = None, pause_seconds: float = 0.0, sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run and score every case; returns the record (R11): raw and stored outputs, scores, cost.

    Guards for a real model: stops before a case once ``budget_usd`` is spent (``not_run: budget``),
    and stops after the first case that ends in ``rate_limited`` (the SDK has already retried), so the
    remaining cases are ``not_run: rate_limited`` instead of each being retried into the limit again.
    A ``billing`` failure (HTTP 402, no credit, quota used up) stops the run the same way at once
    (``not_run: billing``): every further request would be refused the same way, and it says nothing
    about the cases. A rejected key (``auth``: HTTP 401/403, Gemini's 400 API_KEY_INVALID) stops it the
    same way (``not_run: auth``). ``pause_seconds`` waits between cases (calls are already sequential).
    Ctrl-C or an exception part way (``interrupted`` / ``crashed``) also stops it, and the record still
    comes back with every case that finished; the case it hit is ``failed:<code>`` (its cost counted).

    Each output also keeps what the case cost and how long it took (pauses excluded), and the record
    keeps the whole run's time, so ``diff`` can show them next to an earlier run (not scored).
    """
    started = clock()
    spent = Decimal(0)
    results, runs = [], []
    stop: str | None = None
    for i, case in enumerate(cases):
        if stop is None and budget_usd is not None and spent >= budget_usd:
            stop = "budget"
        if stop is not None:
            results.append(case_result(case, [], not_run=stop))
            runs.append({"id": case.id, "steps": [], "cost_usd": "0", "seconds": 0.0})
            continue
        case_started: float | None = None  # None: stopped during the pause, before the case began
        last_call = _last_call_id(session_factory)
        try:
            if i and pause_seconds > 0:
                sleep(pause_seconds)
            case_started = clock()
            steps = run_case(session_factory, client, case)
        except (KeyboardInterrupt, Exception) as exc:  # noqa: BLE001 - kept in the record, never swallowed silently
            # Ctrl-C or a crash part way: keep every case that finished. This case is not scored (its
            # finished steps are dropped), but what its calls cost is still counted.
            stop = "interrupted" if isinstance(exc, KeyboardInterrupt) else "crashed"
            case_cost = _cost_since(session_factory, last_call)
            spent += case_cost
            results.append(case_result(case, [], not_run=f"failed:{stop}"))
            runs.append({"id": case.id, "steps": [], "cost_usd": str(case_cost),
                         "seconds": 0.0 if case_started is None else round(clock() - case_started, 1)})
            if stop == "crashed":  # where, not what: the message could carry request or output text
                print(f"case {case.id} crashed: {type(exc).__name__} (the record keeps the cases before it)\n"
                      + "".join(traceback.format_tb(exc.__traceback__)), file=sys.stderr)
            continue
        case_seconds = round(clock() - case_started, 1)
        if steps and steps[-1].code in STOP_CODES:
            stop = steps[-1].code
        case_cost = sum((s.cost_usd for s in steps), Decimal(0))
        spent += case_cost
        scores = []
        for n, s in enumerate(steps):
            if s.raw is None or s.stored is None:
                break
            scores.append(score_step(case, n, s.raw, s.stored))
        not_run = None
        if len(scores) < len(case.steps):
            last = steps[-1] if steps else None
            not_run = f"{last.outcome}:{last.code}" if last else "no steps"
        results.append(case_result(case, scores, not_run=not_run))
        runs.append({"id": case.id, "steps": [{"raw": s.raw, "stored": s.stored} for s in steps[: len(scores)]],
                     "cost_usd": str(case_cost), "seconds": case_seconds})
    model = client.provider.model_for("main") or "unknown"
    record = {
        "format": RECORD_FORMAT,
        "prompt_version": st.STATE_PROMPT_VERSION,
        "fingerprint": prompt_fingerprint(),
        "provider": client.provider.name,
        "model": model,
        "cost_usd": str(spent),
        "elapsed_seconds": round(clock() - started, 1),
        "cases": results,
        "outputs": runs,
    }
    record["totals"] = totals(results)
    return record


def rescore(record: dict[str, Any], cases: dict[str, Case], *, write: bool = False) -> list[str]:
    """Score a record's outputs again with the current scorer and cases; return what differs (R13).

    With ``write`` the record's case scores and totals are replaced by the new ones (the outputs,
    cost and fingerprint stay as recorded): re-scoring after a scorer fix needs no model call.
    """
    diffs = []
    by_id = {c["id"]: c for c in record["cases"]}
    for out in record["outputs"]:
        case = cases.get(out["id"])
        if case is None:
            diffs.append(f"{out['id']}: no such case")
            continue
        old = by_id[out["id"]]
        steps = [score_step(case, n, s["raw"], s["stored"]) for n, s in enumerate(out["steps"])]
        new = case_result(case, steps, not_run=old.get("not_run"))
        if new != old:
            diffs.append(f"{out['id']}: scores differ from the record")
            if write:
                record["cases"][record["cases"].index(old)] = new
    if totals(record["cases"]) != record["totals"]:
        diffs.append("totals differ from the cases")
        if write:
            record["totals"] = totals(record["cases"])
    return diffs


# --- baseline and regression (R12) ---------------------------------------------------------------

def baseline_entry(record: dict[str, Any]) -> dict[str, Any]:
    t = record["totals"]
    return {"points": t["points"], "max": t["max"], "mandatory_failures": t["mandatory_failures"],
            "false_agreed": t["false_agreed"]}


def compare(totals_now: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Reasons the result is a regression against the baseline entry (empty list = no regression)."""
    reasons = []
    if totals_now["mandatory_failures"]:
        reasons.append(f"mandatory checks failed {totals_now['mandatory_failures']} time(s)")
    if totals_now["false_agreed"]:
        reasons.append(f"false agreements: {totals_now['false_agreed']} (must be 0)")
    for k in JUDGED:
        drop = baseline["points"][k] - totals_now["points"][k]
        if drop >= REGRESSION_DROP:
            reasons.append(f"{k}: {totals_now['points'][k]} vs baseline {baseline['points'][k]} (-{drop})")
    return reasons


# --- record and baseline format (R11, R12) -------------------------------------------------------
# Checked before rescore / compare read a file, so a hand-edited or truncated record is reported by
# path instead of failing with a KeyError. The shapes follow what run_cases / baseline_entry write;
# the point names come from POINTS, so they follow the scorer.

RECORD_FORMAT = 1

_INT = {"type": "integer"}
_COUNTS = {"type": "object", "properties": dict.fromkeys(POINTS, _INT), "required": list(POINTS),
           "additionalProperties": False}
_STEP_SCORE = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["initial", "update"]},
        "failures": {"type": "array", "items": {"type": "string", "enum": list(MANDATORY)}},
        "points": _COUNTS, "max": _COUNTS, "false_agreed": _INT, "extra_issues": _INT, "downgraded": _INT,
    },
    "required": ["mode", "failures", "points", "max", "false_agreed", "extra_issues", "downgraded"],
    "additionalProperties": False,
}
_CASE_RESULT = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "passed": {"type": "boolean"}, "not_run": {"type": ["string", "null"]},
                   "steps": {"type": "array", "items": _STEP_SCORE}},
    "required": ["id", "passed", "not_run", "steps"],
    "additionalProperties": False,
}
_TOTALS_KEYS = ("cases", "failed_cases", "mandatory_failures", "false_agreed", "extra_issues", "downgraded")
_TOTALS = {
    "type": "object",
    "properties": {**dict.fromkeys(_TOTALS_KEYS, _INT), "points": _COUNTS, "max": _COUNTS},
    "required": [*_TOTALS_KEYS, "points", "max"],
    "additionalProperties": False,
}
_OUTPUT = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        # raw: whatever the model returned (a schema mismatch is a score, not a format error)
        "steps": {"type": "array", "items": {"type": "object", "properties": {"raw": {}, "stored": {"type": "object"}},
                                             "required": ["raw", "stored"], "additionalProperties": False}},
        # optional (records before 2026-12-31 have neither): what the case cost and took; read by diff only
        "cost_usd": {"type": "string"}, "seconds": {"type": "number"},
    },
    "required": ["id", "steps"],
    "additionalProperties": False,
}
RECORD_SCHEMA = {
    "type": "object",
    "properties": {
        "format": _INT, "prompt_version": {"type": "string"}, "fingerprint": {"type": "string"},
        "provider": {"type": "string"}, "model": {"type": "string"}, "cost_usd": {"type": "string"},
        "elapsed_seconds": {"type": "number"},  # optional, as the outputs' cost_usd / seconds
        "cases": {"type": "array", "items": _CASE_RESULT}, "outputs": {"type": "array", "items": _OUTPUT},
        "totals": _TOTALS,
    },
    "required": ["format", "prompt_version", "fingerprint", "provider", "model", "cost_usd", "cases", "outputs", "totals"],
    "additionalProperties": False,
}
BASELINE_ENTRY_SCHEMA = {
    "type": "object",
    "properties": {"points": _COUNTS, "max": _COUNTS, "mandatory_failures": _INT, "false_agreed": _INT},
    "required": ["points", "max", "mandatory_failures", "false_agreed"],
    "additionalProperties": False,
}


def _count_problems(where: str, points: dict[str, int], mx: dict[str, int]) -> list[str]:
    return [f"{where}: {k} is {points[k]} of {mx[k]}" for k in POINTS if not 0 <= points[k] <= mx[k]]


def _cost_problems(where: str, value: str) -> list[str]:
    try:
        cost = Decimal(value)
    except ArithmeticError:
        return [f"{where}: not a decimal number"]
    if not cost.is_finite():
        return [f"{where}: not a decimal number"]
    return [f"{where}: negative"] if cost < 0 else []


def validate_record(record: Any, cases: dict[str, Case] | None = None, *, committed: bool = False) -> list[str]:
    """Problems with a record file (empty list = valid). ``cases`` also checks it against the case set.

    ``committed``: the record is meant for ``eval/runs/`` (a FakeProvider record must not go there).
    Messages name fields and case ids, never output text.
    """
    try:
        validate_schema(record, RECORD_SCHEMA)
    except SchemaError as exc:
        return [f"format: {exc}"]
    problems = []
    if record["format"] != RECORD_FORMAT:
        problems.append(f"format: {record['format']} (this scorer reads format {RECORD_FORMAT})")
    problems += _cost_problems("cost_usd", record["cost_usd"])
    if record.get("elapsed_seconds", 0) < 0:
        problems.append("elapsed_seconds: negative")
    for o in record["outputs"]:
        if "cost_usd" in o:
            problems += _cost_problems(f"case {o['id']} cost_usd", o["cost_usd"])
        if o.get("seconds", 0) < 0:
            problems.append(f"case {o['id']} seconds: negative")
    if committed and record["provider"] == "fake":
        problems.append("provider: fake (a FakeProvider record is not a measurement; do not commit it)")
    ids = [c["id"] for c in record["cases"]]
    if len(set(ids)) != len(ids):
        problems.append("cases: a case appears twice")
    if [o["id"] for o in record["outputs"]] != ids:
        problems.append("outputs: case ids differ from cases (same ids, same order)")
    outputs = {o["id"]: o for o in record["outputs"]}
    for c in record["cases"]:
        where = f"case {c['id']}"
        out = outputs.get(c["id"])
        if out is not None and len(out["steps"]) != len(c["steps"]):
            problems.append(f"{where}: {len(out['steps'])} outputs for {len(c['steps'])} scored steps")
        for n, s in enumerate(c["steps"]):
            problems += _count_problems(f"{where} steps[{n}]", s["points"], s["max"])
            if len(set(s["failures"])) != len(s["failures"]):
                problems.append(f"{where} steps[{n}]: a failure is listed twice")
        failed = c["not_run"] is not None or any(s["failures"] for s in c["steps"])
        case = (cases or {}).get(c["id"])
        if cases is not None and case is None:
            problems.append(f"{where}: no such case")
        if case is not None:
            failed = failed or len(c["steps"]) != len(case.steps)
            if len(c["steps"]) > len(case.steps):
                problems.append(f"{where}: {len(c['steps'])} steps scored, the case has {len(case.steps)}")
            for n, (s, cs) in enumerate(zip(c["steps"], case.steps, strict=False)):
                if s["mode"] != cs.mode:
                    problems.append(f"{where} steps[{n}]: mode {s['mode']}, the case says {cs.mode}")
        if c["passed"] == failed:
            problems.append(f"{where}: passed is {c['passed']} but the steps say otherwise")
    if totals(record["cases"]) != record["totals"]:
        problems.append("totals: differ from the cases")
    return problems


def validate_baseline(baseline: Any) -> list[str]:
    """Problems with ``eval/baseline.json``: {prompt version: {model: baseline_entry}} (empty list = valid)."""
    if not isinstance(baseline, dict):
        return ["baseline: expected {prompt version: {model: entry}}"]
    problems = []
    for version, models in baseline.items():
        if not isinstance(models, dict):
            problems.append(f"baseline {version}: expected {{model: entry}}")
            continue
        for model, entry in models.items():
            where = f"baseline ({version}, {model})"
            try:
                validate_schema(entry, BASELINE_ENTRY_SCHEMA)
            except SchemaError as exc:
                problems.append(f"{where}: {exc}")
                continue
            problems += _count_problems(where, entry["points"], entry["max"])
            if entry["mandatory_failures"] < 0 or entry["false_agreed"] < 0:
                problems.append(f"{where}: negative count")
    return problems


def compare_report(record: dict[str, Any], entry: dict[str, Any], *, version: str) -> str:
    """Side-by-side text of a record against a baseline entry, ending with the R12 verdict.

    Only the verdict decides; the other rows are there to read (``compare`` is the rule).
    """
    t = record["totals"]
    head = f"{'':<20} {'baseline':>9} {'now':>9} {'diff':>6}  rule"
    lines = [
        f"record:   {record['prompt_version']} / {record['model']} (fingerprint {record['fingerprint']}, "
        f"provider {record['provider']}, cost ${record['cost_usd']})",
        f"baseline: {version} / {record['model']}",
        "", head, "-" * len(head),
    ]
    for k in POINTS:
        b, n = entry["points"][k], t["points"][k]
        was, now = f"{b}/{entry['max'][k]}", f"{n}/{t['max'][k]}"
        rule = f"regression at -{REGRESSION_DROP} or more" if k in JUDGED else "not judged"
        lines.append(f"{k:<20} {was:>9} {now:>9} {n - b:>+6}  {rule}")
    for k in ("mandatory_failures", "false_agreed"):
        lines.append(f"{k:<20} {entry[k]:>9} {t[k]:>9} {t[k] - entry[k]:>+6}  must be 0")
    if entry["max"] != t["max"]:
        changed = [k for k in POINTS if entry["max"][k] != t["max"][k]]
        lines.append(f"note: the maximum differs for {', '.join(changed)} (cases or expectations changed, "
                     "or cases were not run): the numbers are not like for like")
    failed = [(c["id"], c["not_run"] or ",".join(sorted({f for s in c["steps"] for f in s["failures"]})))
              for c in record["cases"] if not c["passed"]]
    if failed:
        lines.append("failed cases: " + "; ".join(f"{i} ({why})" for i, why in failed))
    reasons = compare(t, entry)
    lines.append("")
    lines.append("REGRESSION: " + "; ".join(reasons) if reasons else f"no regression against ({version}, {record['model']})")
    return "\n".join(lines)


# --- run against run (re-taking the baseline) ------------------------------------------------------
# One page for "what changed since the previous run": per case pass/fail, the judged points, cost and
# time. It reads the scores the records already hold (no re-scoring, no new rule); the regression
# verdict stays with ``compare`` and the baseline (R12).

def _verdict(case: dict[str, Any] | None) -> str:
    if case is None:
        return "-"
    return "skip" if case["not_run"] else ("ok" if case["passed"] else "FAIL")


def _change(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    if before is None:
        return "new"
    if after is None:
        return "gone"
    b, a = before["passed"], after["passed"]
    if b and not a:
        return "BROKE"
    if a and not b:
        return "fixed"
    return "same" if a else "still"


def _points_cell(before: dict[str, Any] | None, after: dict[str, Any] | None, k: str) -> str:
    def part(c: dict[str, Any]) -> tuple[int, int]:
        t = totals([c])
        return t["points"][k], t["max"][k]

    if after is None:
        return "-"
    a = part(after)
    if before is None or part(before) == a:
        return f"{a[0]}/{a[1]}"
    b = part(before)
    return f"{b[0]}>{a[0]}/{a[1]}" if b[1] == a[1] else f"{b[0]}/{b[1]}>{a[0]}/{a[1]}"


def _money(value: str | None) -> str:
    return "?" if value is None else f"${Decimal(value):.4f}"


def _secs(value: float | None) -> str:
    return "?" if value is None else f"{value:.0f}s"


def _pair(b: str, a: str) -> str:
    return a if b in (a, "-") else f"{b}>{a}"  # "-": the case is not in that record


def diff_report(before: dict[str, Any], after: dict[str, Any]) -> str:
    """One page comparing two records case by case: pass/fail, judged points, cost and time.

    Cells read ``before>after`` when they changed and just the value when they did not; ``?`` is a
    value the record does not hold (records written before per-case cost and time were kept).
    """
    def label(r: dict[str, Any]) -> str:
        return (f"{r['prompt_version']} / {r['provider']}/{r['model']} (fingerprint {r['fingerprint']}, "
                f"{len(r['cases'])} cases)")

    b_cases = {c["id"]: c for c in before["cases"]}
    a_cases = {c["id"]: c for c in after["cases"]}
    b_out = {o["id"]: o for o in before["outputs"]}
    a_out = {o["id"]: o for o in after["outputs"]}
    ids = [c["id"] for c in after["cases"]] + [i for i in b_cases if i not in a_cases]

    head = (f"{'case':<26} {'before':<6} {'after':<6} {'change':<6} "
            + " ".join(f"{k:>9}" for k in JUDGED) + f" {'false_agr':>9} {'cost':>17} {'time':>9}")
    lines = [f"before: {label(before)}", f"after:  {label(after)}"]
    if before["fingerprint"] != after["fingerprint"]:
        lines.append("note: the prompt differs (fingerprint), so a change may come from the prompt, not the model")
    if before["model"] != after["model"] or before["provider"] != after["provider"]:
        lines.append("note: the model differs")
    lines += ["", head, "-" * len(head)]
    counts: dict[str, list[str]] = {}
    for i in ids:
        b, a = b_cases.get(i), a_cases.get(i)
        change = _change(b, a)
        counts.setdefault(change, []).append(i)
        fa = "-" if a is None else str(totals([a])["false_agreed"])
        bo, ao = b_out.get(i, {}), a_out.get(i, {})
        cost = _pair(_money(bo.get("cost_usd")) if b else "-", _money(ao.get("cost_usd")) if a else "-")
        secs = _pair(_secs(bo.get("seconds")) if b else "-", _secs(ao.get("seconds")) if a else "-")
        cells = " ".join(f"{_points_cell(b, a, k):>9}" for k in JUDGED)
        lines.append(f"{i:<26} {_verdict(b):<6} {_verdict(a):<6} {change:<6} {cells} {fa:>9} {cost:>17} {secs:>9}")
    lines.append("-" * len(head))

    bt, at = before["totals"], after["totals"]

    def passed(t: dict[str, Any]) -> str:
        return f"{t['cases'] - t['failed_cases']}/{t['cases']}"

    def pts(t: dict[str, Any], k: str) -> str:
        return f"{t['points'][k]}/{t['max'][k]}"

    b_cost, a_cost = Decimal(before["cost_usd"]), Decimal(after["cost_usd"])
    b_time, a_time = before.get("elapsed_seconds"), after.get("elapsed_seconds")
    time_diff = "" if b_time is None or a_time is None else f" ({a_time - b_time:+.0f}s)"
    lines += [
        f"passed:             {passed(bt)} -> {passed(at)}",
        *(f"{k + ':':<19} {pts(bt, k)} -> {pts(at, k)}" for k in JUDGED),
        f"mandatory failures: {bt['mandatory_failures']} -> {at['mandatory_failures']}",
        f"false agreements:   {bt['false_agreed']} -> {at['false_agreed']}",
        f"cost:               ${b_cost} -> ${a_cost} ({a_cost - b_cost:+})",
        f"time:               {_secs(b_time)} -> {_secs(a_time)}{time_diff}",
    ]
    for change in ("BROKE", "fixed", "still", "new", "gone"):
        if counts.get(change):
            lines.append(f"{change}: {', '.join(counts[change])}")
    lines += ["", "for reading only: the regression verdict is `compare` against the baseline (R12)"]
    return "\n".join(lines)


# --- prompt fingerprint (R14)--------------------------------------------------------------------

def prompt_fingerprint() -> str:
    """Hash of what decides the model's input: system prompts, schema and the user prompt layout."""
    t = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    msg = st.render_message(Item(id=1, author_name="Alice Example", published_at=t, body_text="Body."), "en")
    ev = [Event(kind="ietf.id_action", ref="draft-example-x-01", occurred_at=t)]
    users = [
        st.build_user_prompt(mode=mode, language="en", subject="Subject", messages=[msg], events=ev, previous=prev)
        for mode, prev in (("initial", None), ("update", {"status_line": "s"}), ("continue", {"status_line": "s"}))
    ]
    payload = {
        "system": {kind: st.system_prompt(kind) for kind in ["", *sorted(st.FRAGMENTS)]},
        "schema": st.STATE_SCHEMA,
        "user": users,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def check_prompt_version(known: dict[str, str] | None = None) -> str | None:
    """None when STATE_PROMPT_VERSION matches the fingerprint table, else what to do."""
    known = KNOWN_FINGERPRINTS if known is None else known
    fp, version = prompt_fingerprint(), st.STATE_PROMPT_VERSION
    if version not in known:
        return f"{version} is not in KNOWN_FINGERPRINTS: add {version!r}: {fp!r} (sounding/evalset.py)"
    if known[version] != fp:
        return (f"the prompt changed (fingerprint {fp}) but STATE_PROMPT_VERSION is still {version}: "
                f"bump STATE_PROMPT_VERSION (sounding/state.py) and add the new version to KNOWN_FINGERPRINTS")
    return None


# --- CLI -----------------------------------------------------------------------------------------

def _record_path(version: str, model: str) -> Path:
    return RUNS_DIR / version / f"{re.sub(r'[^A-Za-z0-9._-]', '_', model)}.json"


def _selected(ids: list[str] | None) -> list[Case]:
    cases = load_cases()
    if ids:
        unknown = set(ids) - {c.id for c in cases}
        if unknown:
            raise SystemExit(f"unknown case: {sorted(unknown)[0]}")
        cases = [c for c in cases if c.id in ids]
    return cases


def cmd_check(_args: argparse.Namespace) -> int:
    cases = load_cases()
    problem = check_prompt_version()
    print(f"{len(cases)} cases ok; prompt {st.STATE_PROMPT_VERSION} fingerprint {prompt_fingerprint()}")
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    return 0


def cmd_check_env(args: argparse.Namespace) -> int:
    """Check an env file for ``run`` without sending anything. 0: ok (warnings allowed), 1: problems, 2: unreadable."""
    from sounding.evalenv import check_env_file

    path = Path(args.env_file).expanduser()
    try:
        cases = _selected(args.case)
        calls = sum(len(c.steps) for c in cases)
        # Rough (chars / 4, as state.py estimates): would a step's messages be split into cheap-tier chunks?
        chunked = any(sum(len(m.body) for m in s.messages) / 4 > st.MAX_INPUT_TOKENS for c in cases for s in c.steps)
        report = check_env_file(path, budget_usd=args.budget_usd, allow_high_budget=args.allow_high_budget,
                                max_budget_usd=MAX_BUDGET_USD, calls=calls, chunked=chunked)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read the env file ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(report.render())
    if report.failed:
        print("env: problems above; fix the file and check again (nothing was sent)")
        return 1
    print("env: ok for run (nothing was sent; the key itself is only tested by the provider)")
    return 0


def cmd_run(args: argparse.Namespace, *, provider: Any = None) -> int:
    """Run the cases against the configured model (manual only; never in CI)."""
    from sounding.cli import run_migrations
    from sounding.config import Settings, get_settings
    from sounding.db import dispose_engine, get_session_factory
    from sounding.llm import build_provider

    from sounding.llm import FakeProvider

    eval_url = os.environ.get("EVAL_DATABASE_URL", "").strip()
    settings = Settings(database_url=eval_url or "postgresql+psycopg://unused@127.0.0.1:1/unused")
    if args.budget_usd > MAX_BUDGET_USD and not args.allow_high_budget:
        print(f"--budget-usd {args.budget_usd} is above {MAX_BUDGET_USD}: add --allow-high-budget if you mean it.",
              file=sys.stderr)
        return 2
    if args.fake:
        # Keyless rehearsal: never builds a real provider, whatever LLM_PROVIDER says.
        cases = _selected(args.case)
        provider = FakeProvider(FixtureResponder(cases, fixture_outputs(args.fake)))
        if args.out and _committed(Path(args.out)):
            print("a --fake record is not a measurement: write it outside eval/runs/", file=sys.stderr)
            return 2
        if not args.out:
            args.out = str(Path(tempfile.gettempdir()) / f"sounding-eval-fake-{args.fake}.json")
    provider = provider or build_provider(settings)
    if provider is None:
        print("LLM_PROVIDER is none: nothing was sent. Set LLM_PROVIDER and LLM_API_KEY to run the evaluation.",
              file=sys.stderr)
        return 2
    if not eval_url:
        print("EVAL_DATABASE_URL is not set: point it at a throwaway PostgreSQL (see scripts/test.sh).", file=sys.stderr)
        return 2
    if args.budget_usd <= 0:
        print("--budget-usd must be above 0", file=sys.stderr)
        return 2
    problem = check_prompt_version()
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    cases = _selected(args.case)
    model = provider.model_for("main") or "unknown"
    path = Path(args.out) if args.out else _record_path(st.STATE_PROMPT_VERSION, model)
    # The run to diff against: --previous, else the record this run is about to overwrite. Read now,
    # before anything is sent; a bad --previous stops here, a bad file at the destination only warns.
    previous = None
    prev_path = Path(args.previous) if args.previous else (path if path.exists() else None)
    if prev_path is not None:
        previous, problems = _read_record(prev_path)
        if problems:
            print(f"previous record {prev_path}: {'; '.join(problems)}", file=sys.stderr)
            if args.previous:
                return 2
            print("(this run will not be diffed against it)", file=sys.stderr)
        else:
            print(f"will diff against the previous record {prev_path}", file=sys.stderr)
    os.environ["DATABASE_URL"] = eval_url
    get_settings.cache_clear()
    dispose_engine()
    run_migrations()
    sf = get_session_factory()
    with sf() as s:
        if s.scalar(select(func.count()).select_from(Source)):
            print("EVAL_DATABASE_URL is not empty: use a fresh throwaway database.", file=sys.stderr)
            return 2
    # A fresh database, so the "daily" budget is this run's budget (checked before every call).
    client = LLMClient(provider, sf, tz=settings.tz, daily_budget_usd=args.budget_usd,
                       default_max_tokens=settings.llm_max_output_tokens)
    print(f"running {len(cases)} cases with {provider.name}/{provider.model_for('main')} "
          f"(budget ${args.budget_usd}, pause {args.pause_seconds}s)", file=sys.stderr)
    record = run_cases(sf, client, cases, budget_usd=args.budget_usd, pause_seconds=args.pause_seconds)
    # billing / rejected key (never ran), or interrupted / crashed / budget / rate limit (partial)
    stop = no_measurement_stop(record)
    if stop and not args.out:  # not a measurement: never over a committed record in eval/runs/
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", record["model"])
        path = Path(tempfile.gettempdir()) / f"sounding-eval-{stop[0]}-{safe}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_record(path, record)
    print(format_table(record))
    if previous is not None and not stop:  # not a measurement: nothing to diff
        _emit_diff(previous, record, args.diff_report)
    print(f"cost: ${record['cost_usd']}  time: {record['elapsed_seconds']:.0f}s  record: {path}")
    if stop:
        print(stop[1], file=sys.stderr)
        return STOP_EXIT.get(stop[0], 2)
    return 0 if record["totals"]["failed_cases"] == 0 else 1


def _read_record(path: Path) -> tuple[Any, list[str]]:
    record, err = _read_json(path)
    return record, [err] if err else validate_record(record)


def _emit_diff(before: dict[str, Any], after: dict[str, Any], report_path: str | None) -> None:
    report = diff_report(before, after)
    print()
    print(report)
    if report_path:
        Path(report_path).write_text(report + "\n", encoding="utf-8")


def _write_record(path: Path, record: dict[str, Any]) -> None:
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _read_json(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, f"{path}: cannot read ({type(exc).__name__})"


def _committed(path: Path) -> bool:
    return path.resolve().is_relative_to(RUNS_DIR.resolve())


def cmd_validate(args: argparse.Namespace) -> int:
    """Check the format of records and of the baseline (no scoring; ``rescore`` re-scores)."""
    cases = {c.id: c for c in load_cases()}
    paths = [Path(p) for p in args.records] or sorted(RUNS_DIR.glob("*/*.json"))
    bad = 0
    for p in paths:
        record, err = _read_json(p)
        problems = [err] if err else validate_record(record, cases, committed=_committed(p))
        if not problems and _committed(p) and record["prompt_version"] != p.parent.name:
            problems = [f"prompt_version {record['prompt_version']} but the directory is {p.parent.name}"]
        print(f"{p}: {'ok' if not problems else '; '.join(problems)}")
        bad += bool(problems)
    base_path = Path(args.baseline)
    if base_path.exists():
        baseline, err = _read_json(base_path)
        problems = [err] if err else validate_baseline(baseline)
        print(f"{base_path}: {'ok' if not problems else '; '.join(problems)}")
        bad += bool(problems)
    else:
        print(f"{base_path}: none yet")
    return 1 if bad else 0


def cmd_rescore(args: argparse.Namespace) -> int:
    cases = {c.id: c for c in load_cases()}
    paths = [Path(p) for p in args.records] or sorted(RUNS_DIR.glob("*/*.json"))
    bad = 0
    for p in paths:
        record, err = _read_json(p)
        problems = [err] if err else validate_record(record, cases)
        diffs = problems or rescore(record, cases, write=args.write)
        if args.write and diffs and not problems:
            _write_record(p, record)
            print(f"{p}: rewritten ({'; '.join(diffs)})")
            continue
        print(f"{p}: {'ok' if not diffs else '; '.join(diffs)}")
        bad += bool(diffs)
    return 1 if bad else 0


def cmd_compare(args: argparse.Namespace) -> int:
    """Exit 0: no regression, 1: regression, 2: cannot compare (no baseline entry, invalid file)."""
    record, err = _read_json(Path(args.record))
    problems = [err] if err else validate_record(record)
    base_path = Path(args.baseline)
    baseline: Any = {}
    if base_path.exists():
        baseline, err = _read_json(base_path)
        problems += [err] if err else validate_baseline(baseline)
    if problems:
        print("cannot compare: " + "; ".join(problems), file=sys.stderr)
        return 2
    version = args.version or record["prompt_version"]
    entry = baseline.get(version, {}).get(record["model"])
    print(format_table(record))
    if entry is None:
        print(f"no baseline for ({version}, {record['model']}) in {base_path}; candidate entry:")
        print(json.dumps(baseline_entry(record), indent=1, sort_keys=True))
        return 2
    report = compare_report(record, entry, version=version)
    print()
    print(report)
    if args.report:
        Path(args.report).write_text(report + "\n", encoding="utf-8")
    return 1 if compare(record["totals"], entry) else 0


def cmd_diff(args: argparse.Namespace) -> int:
    """Exit 0: the page was printed (whatever changed), 2: a file cannot be read or is not a record."""
    before, problems = _read_record(Path(args.before))
    after, more = _read_record(Path(args.after))
    problems = [f"{args.before}: {p}" for p in problems] + [f"{args.after}: {p}" for p in more]
    if problems:
        print("cannot diff: " + "; ".join(problems), file=sys.stderr)
        return 2
    _emit_diff(before, after, args.report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m sounding.evalset", description="Evaluation set for 'where it stands'.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="load every case and check the prompt version").set_defaults(func=cmd_check)
    e = sub.add_parser("check-env", help="check an env file for run (format, required keys, budget) without "
                                         "sending anything or showing values")
    e.add_argument("--env-file", required=True)
    e.add_argument("--case", action="append", help="only this case (repeatable; changes the call count)")
    e.add_argument("--budget-usd", type=Decimal, default=Decimal("2"), help="the value you will pass to run")
    e.add_argument("--allow-high-budget", action="store_true", help=f"allow --budget-usd above {MAX_BUDGET_USD}")
    e.set_defaults(func=cmd_check_env)
    r = sub.add_parser("run", help="run the cases against the configured model (needs EVAL_DATABASE_URL)")
    r.add_argument("--case", action="append", help="only this case (repeatable)")
    r.add_argument("--budget-usd", type=Decimal, default=Decimal("2"), help="stop when this run has cost this much")
    r.add_argument("--allow-high-budget", action="store_true", help=f"allow --budget-usd above {MAX_BUDGET_USD}")
    r.add_argument("--pause-seconds", type=float, default=0.0, help="wait this long between cases (rate limits)")
    r.add_argument("--fake", choices=FAKE_VARIANTS,
                   help="keyless rehearsal: FakeProvider answers with the fixtures; nothing is sent "
                        "(record goes to the temp directory unless --out, never to eval/runs/)")
    r.add_argument("--out", help="record path (default eval/runs/<prompt-version>/<model>.json)")
    r.add_argument("--previous",
                   help="record to diff this run against (default: the record at the output path, if any)")
    r.add_argument("--diff-report", help="also write the diff against the previous record to this file")
    r.set_defaults(func=cmd_run)
    v = sub.add_parser("validate", help="check the format of records and of the baseline")
    v.add_argument("records", nargs="*")
    v.add_argument("--baseline", default=str(BASELINE_PATH))
    v.set_defaults(func=cmd_validate)
    rs = sub.add_parser("rescore", help="score records again and check the stored scores")
    rs.add_argument("records", nargs="*")
    rs.add_argument("--write", action="store_true",
                    help="replace the stored scores and totals with the new ones (after a scorer change)")
    rs.set_defaults(func=cmd_rescore)
    c = sub.add_parser("compare", help="compare a record with the baseline")
    c.add_argument("record")
    c.add_argument("--baseline", default=str(BASELINE_PATH))
    c.add_argument("--version", help="baseline prompt version to compare with (default: the record's)")
    c.add_argument("--report", help="also write the comparison report to this file")
    c.set_defaults(func=cmd_compare)
    d = sub.add_parser("diff", help="one page of what changed between two records (per case, cost, time)")
    d.add_argument("before")
    d.add_argument("after")
    d.add_argument("--report", help="also write the page to this file")
    d.set_defaults(func=cmd_diff)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
