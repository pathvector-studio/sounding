"""Deterministic quality checks on a built digest body (``digests.body_json``, shape in ``sounding.digest``).

No LLM and no database: the checks read the body only, so they run on every build and on any stored digest.
Each problem is ``{"kind", "where", "detail"}``:

* ``missing_link``: an entry without its link to the source (the digest is summaries plus links, so an entry
  the reader cannot follow back is a defect): a conversation without ``web_url`` or ``latest_url``, an event
  or an article without ``url``;
* ``empty_summary``: a summary that exists but is blank: a conversation state whose ``status_line`` (or a
  non-null ``changed_since_last``) is empty or whitespace, an article ``summary`` that is ``""``.
  ``summary: null`` / ``state: null`` means "not summarized yet" (e.g. ``LLM_PROVIDER=none``) and is not a problem;
* ``duplicate``: the same conversation (id), article (id, or the same link) or event (kind, ref, link)
  listed more than once.

``where`` is ``conversations[<i>]`` / ``events[<i>]`` / ``items[<i>]`` (index in the body) plus the id when
there is one. ``detail`` never contains summary or body text.
"""

from __future__ import annotations

from typing import Any

KINDS = ("missing_link", "empty_summary", "duplicate")


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _norm_url(url: str) -> str:
    """Links that differ only by case of the scheme/host, a trailing slash or a fragment are the same page."""
    u = url.strip().split("#", 1)[0]
    if "://" in u:
        scheme, rest = u.split("://", 1)
        host, sep, path = rest.partition("/")
        u = f"{scheme.lower()}://{host.lower()}{sep}{path}"
    return u.rstrip("/")


def check_digest(body: dict[str, Any]) -> list[dict[str, str]]:
    """Problems in a digest body, in body order (empty list = no problem found)."""
    out: list[dict[str, str]] = []

    def add(kind: str, where: str, detail: str) -> None:
        out.append({"kind": kind, "where": where, "detail": detail})

    seen_conv: dict[Any, str] = {}
    for i, c in enumerate(body.get("conversations") or []):
        where = f"conversations[{i}] id={c.get('id')}"
        if c.get("id") in seen_conv:
            add("duplicate", where, f"same conversation as {seen_conv[c.get('id')]}")
        else:
            seen_conv[c.get("id")] = f"conversations[{i}]"
        for key in ("web_url", "latest_url"):
            if _blank(c.get(key)):
                add("missing_link", where, f"no {key}")
        st = c.get("state")
        if st is not None:
            if _blank(st.get("status_line")):
                add("empty_summary", where, "status_line is empty")
            if st.get("changed_since_last") is not None and _blank(st.get("changed_since_last")):
                add("empty_summary", where, "changed_since_last is empty")

    seen_event: dict[tuple[Any, ...], str] = {}
    for i, e in enumerate(body.get("events") or []):
        where = f"events[{i}]"
        url = e.get("url")
        if _blank(url):
            add("missing_link", where, "no url")
        key = (e.get("kind"), (e.get("ref") or "").lower(), _norm_url(url) if not _blank(url) else None)
        # Without a link, two events are the same only if the ref is there to tell them apart.
        if key[2] is not None or key[1]:
            if key in seen_event:
                add("duplicate", where, f"same event as {seen_event[key]}")
            else:
                seen_event[key] = where

    seen_item: dict[Any, str] = {}
    seen_item_url: dict[str, str] = {}
    for i, it in enumerate(body.get("items") or []):
        where = f"items[{i}] id={it.get('id')}"
        url = it.get("url")
        if it.get("id") in seen_item:
            add("duplicate", where, f"same article as {seen_item[it.get('id')]}")
        else:
            seen_item[it.get("id")] = f"items[{i}]"
            if not _blank(url):
                n = _norm_url(url)
                if n in seen_item_url:
                    add("duplicate", where, f"same link as {seen_item_url[n]}")
                else:
                    seen_item_url[n] = f"items[{i}]"
        if _blank(url):
            add("missing_link", where, "no url")
        if it.get("summary") is not None and _blank(it.get("summary")):
            add("empty_summary", where, "summary is empty")
    return out


def format_problems(problems: list[dict[str, str]]) -> str:
    if not problems:
        return "quality: ok"
    lines = [f"quality: {len(problems)} problem(s)"]
    lines += [f"- {p['kind']}: {p['where']}: {p['detail']}" for p in problems]
    return "\n".join(lines)
