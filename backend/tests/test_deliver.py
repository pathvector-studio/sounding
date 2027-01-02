"""Delivery (spec phase 3, R10/R11): email through a local fake SMTP server, webhook through httpx.MockTransport
and through real local HTTP / HTTPS receivers on 127.0.0.1 (the HTTPS certificates come from a throwaway CA).

Real Postgres. Nothing here connects to an external host.
"""

from __future__ import annotations

import base64
import email
import email.policy
import json
import logging
import smtplib
import socketserver
import ssl
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import formatdate

import httpx
import pytest
from sqlalchemy import func, select, text
from test_digest import END, NOW, add_state, settings as base_settings
from test_select import mksrc, msg, prof

from sounding import deliver, jobs
from sounding.cli import format_status, main
from sounding.config import get_settings
from sounding.db import get_engine, get_session_factory
from sounding.deliver import DeliveryError, build_email, build_webhook_message, deliver_digest, webhook_flavor, webhook_payload
from sounding.models import Delivery, Digest, JobRun

WEBHOOK = "https://example.com/webhook/ZZHOOKTOKEN-8f3a"
DISCORD = "https://discord.com/api/webhooks/123/ZZDISCORDTOKEN"
SLACK = "https://hooks.slack.com/services/dummy/dummy/ZZSLACK"
SMTP_USER = "zz-smtp-user"
SMTP_PASSWORD = "zz-smtp-password-4471"
TO = "you@example.com"
FROM = "sounding@example.com"
SECRETS = [WEBHOOK, "ZZHOOKTOKEN", SMTP_USER, SMTP_PASSWORD, TO, FROM]
BODY_MARKER = "ZZBODYMARKER the body of the message"


@pytest.fixture
def sf(session):
    return get_session_factory()


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    """The in-run retry of a transient error pauses; tests record the pauses instead of sleeping."""
    pauses: list[float] = []
    monkeypatch.setattr(deliver, "_sleep", pauses.append)
    return pauses


def cfg(**kw):
    base = dict(
        delivery_channels="web,email,webhook,atom", webhook_url=WEBHOOK, smtp_host="smtp.example.com", smtp_port=587,
        smtp_user=SMTP_USER, smtp_password=SMTP_PASSWORD, smtp_from=FROM, digest_to=TO,
    )
    base.update(kw)
    return base_settings(**base)


# --- a tiny SMTP server (stdlib only) -----------------------------------------------------------------

class FakeSMTP:
    """Speaks EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT. ``starttls`` decides whether EHLO advertises STARTTLS."""

    def __init__(self, *, starttls: bool = True, auth_ok: bool = True, reject_rcpt: bool = False) -> None:
        self.messages: list[bytes] = []
        self.auth: list[str] = []
        self.rcpts: list[str] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def reply(self, line: str) -> None:
                self.wfile.write(line.encode() + b"\r\n")

            def handle(self) -> None:
                self.reply("220 fake ESMTP")
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return
                    line = raw.decode(errors="replace").rstrip("\r\n")
                    cmd = line.split(" ", 1)[0].upper()
                    if cmd in ("EHLO", "HELO"):
                        self.reply("250-fake")
                        if starttls:
                            self.reply("250-STARTTLS")
                        self.reply("250-AUTH PLAIN")
                        self.reply("250 8BITMIME")
                    elif cmd == "AUTH":
                        blob = line.split(" ")[-1]
                        outer.auth.append(base64.b64decode(blob).decode())
                        self.reply("235 ok" if auth_ok else f"535 bad credentials for {SMTP_USER} / {SMTP_PASSWORD}")
                    elif cmd == "MAIL":
                        self.reply("250 ok")
                    elif cmd == "RCPT":
                        outer.rcpts.append(line.split(":", 1)[1].strip())
                        self.reply(f"550 no such user {TO}" if reject_rcpt else "250 ok")
                    elif cmd == "DATA":
                        self.reply("354 go")
                        chunks = []
                        while True:
                            part = self.rfile.readline()
                            if part in (b".\r\n", b""):
                                break
                            chunks.append(part[1:] if part.startswith(b"..") else part)
                        outer.messages.append(b"".join(chunks))
                        self.reply("250 queued")
                    elif cmd == "QUIT":
                        self.reply("221 bye")
                        return
                    else:
                        self.reply("250 ok")

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def parsed(self, n: int = -1):
        return email.message_from_bytes(self.messages[n], policy=email.policy.default)


class NoTLSSMTP(smtplib.SMTP):
    """Real smtplib over a socket, but STARTTLS is a no-op (the fake server has no certificate)."""

    def starttls(self, *a, **k):  # noqa: D401
        self.starttls_seen = True
        return 220, b"ready"


@pytest.fixture
def smtp(monkeypatch):
    srv = FakeSMTP()
    calls: list[tuple] = []

    def opener(host, port, timeout, implicit_tls, local_hostname):
        calls.append((host, port, timeout, implicit_tls, local_hostname))
        return NoTLSSMTP("127.0.0.1", srv.port, timeout=5)

    monkeypatch.setattr(deliver, "_open_smtp", opener)
    srv.calls = calls
    yield srv
    srv.close()


class Hook:
    """httpx.MockTransport that records requests and answers from ``responses`` (a status, (status, headers) or an exception)."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses) or [204]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, tuple):
            return httpx.Response(r[0], headers=r[1])
        return httpx.Response(r)

    @property
    def n(self) -> int:
        return len(self.requests)

    def payload(self, i: int = -1):
        return json.loads(self.requests[i].content)


@pytest.fixture
def hook(monkeypatch):
    h = Hook()
    monkeypatch.setattr(deliver, "HTTP_TRANSPORT", httpx.MockTransport(h))
    return h


def use_hook(monkeypatch, *responses) -> Hook:
    h = Hook(*responses)
    monkeypatch.setattr(deliver, "HTTP_TRANSPORT", httpx.MockTransport(h))
    return h


# --- data ---------------------------------------------------------------------------------------------

def body_with(n_convs: int = 1, subject: str = "Encoding choice <b>for</b> the draft", status_line: str = "Authors converge on option B") -> dict:
    return {
        "period": {"start": "2026-10-01T07:00+09:00", "end": "2026-10-02T07:00+09:00", "tz": "Asia/Tokyo"},
        "language": "en", "generated_at": "2026-10-01T22:00:00+00:00", "quiet": False,
        "health": [{"kind": "llm_disabled", "detail": ""}],
        "conversations": [
            {"id": i, "list": "ops-wg", "subject": f"{subject} {i}", "state": {"version": 1, "status_line": status_line, "changed_since_last": "B gained support"},
             "new_messages": 2, "participants": ["Alice Example"], "score": 1.0,
             "web_url": f"https://digest.example.com/conversations/{i}", "latest_url": "javascript:alert(1)"}
            for i in range(1, n_convs + 1)
        ],
        "events": [{"kind": "ietf.last_call", "label": "Last Call", "ref": "draft-example-foo-03", "title": "Last Call: draft-example-foo",
                    "occurred_at": "2026-10-01T12:00+00:00", "url": "https://datatracker.example.org/doc/draft-example-foo/", "list": "ops-wg"}],
        "items": [{"id": 1, "title": "An article <i>x</i>", "url": "javascript:alert(2)", "feed": "https://blog.example.com/feed", "summary": "A short summary."}],
        "counts": {"conversations": n_convs, "items": 1, "events": 1, "events_total": 1},
    }


def mkdigest(session, *, days_ago: int = 0, body: dict | None = None, language: str = "en") -> Digest:
    end = END - timedelta(days=days_ago)
    d = Digest(period_start=end - timedelta(hours=24), period_end=end, language=language, body_json=body or body_with())
    session.add(d)
    session.commit()
    return d


def rows(session) -> dict[tuple[int, str], Delivery]:
    session.expire_all()
    return {(d.digest_id, d.channel): d for d in session.scalars(select(Delivery))}


# --- settings -----------------------------------------------------------------------------------------

def test_enabled_channels_parsing_and_secret_repr():
    s = base_settings(delivery_channels=" Email, webhook,,WEB ", webhook_url=WEBHOOK, smtp_password=SMTP_PASSWORD, smtp_user=SMTP_USER, digest_to=TO)
    assert s.enabled_channels == {"email", "webhook", "web"}
    assert base_settings().enabled_channels == {"web", "atom"}
    rep = repr(s) + str(s)
    for secret in (WEBHOOK, SMTP_PASSWORD, SMTP_USER, TO):
        assert secret not in rep


@pytest.mark.parametrize("kw,channel,expected", [
    ({}, "email", None), ({}, "webhook", None),
    ({"webhook_url": ""}, "webhook", "not_configured"),
    ({"webhook_url": "https://example.com/change-me-webhook"}, "webhook", "not_configured"),
    ({"webhook_url": "javascript:alert(1)"}, "webhook", "not_configured"),
    ({"smtp_host": ""}, "email", "not_configured"),
    ({"smtp_host": "change-me-host"}, "email", "not_configured"),
    ({"smtp_from": ""}, "email", "not_configured"),
    ({"digest_to": "change-me@example.com"}, "email", "not_configured"),
    ({"smtp_user": "change-me-smtp-user"}, "email", "not_configured"),
    ({"smtp_password": "change-me-smtp-password"}, "email", "not_configured"),
    ({"smtp_user": "", "smtp_password": ""}, "email", None),  # no login is allowed
])
def test_config_error(kw, channel, expected):
    assert deliver.config_error(cfg(**kw), channel) == expected


# --- email content ------------------------------------------------------------------------------------

def test_email_has_text_and_html_with_escaped_content_and_http_links_only():
    m = build_email(cfg(), body_with(2), "en", 7)
    assert m["Subject"] == "Sounding digest — 2026-10-01 07:00 - 2026-10-02 07:00 (Asia/Tokyo)"
    assert m["To"] == TO and m["From"] == FROM
    assert m["Message-ID"].endswith("@sounding.invalid>")
    plain = m.get_body(preferencelist=("plain",)).get_content()
    html_part = m.get_body(preferencelist=("html",)).get_content()
    assert m.get_content_type() == "multipart/alternative"
    assert "Encoding choice <b>for</b> the draft 1" in plain and "https://digest.example.com/conversations/2" in plain
    assert "https://digest.example.com/digests/7" in plain and "https://digest.example.com/digests/7" in html_part
    assert "javascript:" not in plain.lower() and "javascript:" not in html_part.lower()
    assert "&lt;b&gt;for&lt;/b&gt;" in html_part and "<b>for</b>" not in html_part  # escaped
    assert "&lt;i&gt;x&lt;/i&gt;" in html_part
    assert 'href="https://digest.example.com/conversations/1"' in html_part
    assert 'href="https://datatracker.example.org/doc/draft-example-foo/"' in html_part
    assert 'href="javascript' not in html_part


def test_email_subject_and_body_in_japanese():
    body = body_with()
    body["language"] = "ja"
    m = build_email(cfg(), body, "ja", 1)
    assert m["Subject"].startswith("Sounding ダイジェスト — ")
    assert "動きがあった会話" in m.get_body(preferencelist=("plain",)).get_content()


def test_email_multiple_recipients_and_header_injection_is_refused():
    m = build_email(cfg(digest_to="a@example.com, b@example.com"), body_with(), "en", 1)
    assert m["To"] == "a@example.com, b@example.com"
    with pytest.raises(ValueError):
        build_email(cfg(digest_to="a@example.com\r\nBcc: x@example.com"), body_with(), "en", 1)


def test_send_email_over_fake_smtp(smtp):
    deliver.send_email(cfg(), body_with(), "en", 3)
    assert len(smtp.messages) == 1 and smtp.calls == [("smtp.example.com", 587, 30.0, False, "digest.example.com")]
    assert smtp.auth == [f"\0{SMTP_USER}\0{SMTP_PASSWORD}"]
    assert smtp.rcpts == [f"<{TO}>"]
    got = smtp.parsed()
    assert "Encoding choice" in got.get_body(preferencelist=("plain",)).get_content()
    assert got.get_body(preferencelist=("html",)) is not None


def test_send_email_no_login_without_user(smtp):
    deliver.send_email(cfg(smtp_user="", smtp_password=""), body_with(), "en", 3)
    assert smtp.auth == [] and len(smtp.messages) == 1


def test_port_465_is_implicit_tls_and_certificates_are_verified(monkeypatch):
    seen = {}

    class Rec:
        def __init__(self, host, port, timeout=None, local_hostname=None, context=None):
            seen.update(host=host, port=port, ctx=context)
            raise OSError("no network in tests")

    monkeypatch.setattr(smtplib, "SMTP_SSL", Rec)
    with pytest.raises(DeliveryError) as ei:
        deliver.send_email(cfg(smtp_port=465), body_with(), "en", 1)
    assert ei.value.code == "connect_error" and seen["port"] == 465
    assert seen["ctx"].verify_mode == ssl.CERT_REQUIRED and seen["ctx"].check_hostname


def test_server_without_starttls_fails_and_never_falls_back_to_plaintext():
    srv = FakeSMTP(starttls=False)
    try:
        orig = deliver._open_smtp
        deliver._open_smtp = lambda host, port, timeout, implicit, local: smtplib.SMTP("127.0.0.1", srv.port, timeout=5)
        try:
            with pytest.raises(DeliveryError) as ei:
                deliver.send_email(cfg(), body_with(), "en", 1)
        finally:
            deliver._open_smtp = orig
        assert ei.value.code == "starttls_unavailable"
        assert srv.auth == [] and srv.messages == []  # neither the password nor the digest was sent
    finally:
        srv.close()


def test_starttls_context_verifies_certificates(monkeypatch):
    seen = {}

    class Fake:
        def ehlo(self): pass
        def has_extn(self, name): return True
        def starttls(self, context=None): seen["ctx"] = context
        def login(self, u, p): pass
        def send_message(self, m): pass
        def quit(self): pass

    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: Fake())
    deliver.send_email(cfg(), body_with(), "en", 1)
    assert seen["ctx"].verify_mode == ssl.CERT_REQUIRED and seen["ctx"].check_hostname


@pytest.mark.parametrize("server_kw,code", [({"auth_ok": False}, "smtp_auth_failed"), ({"reject_rcpt": True}, "smtp_refused")])
def test_smtp_errors_become_tokens_without_server_text(monkeypatch, server_kw, code):
    srv = FakeSMTP(**server_kw)
    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: NoTLSSMTP("127.0.0.1", srv.port, timeout=5))
    try:
        with pytest.raises(DeliveryError) as ei:
            deliver.send_email(cfg(), body_with(), "en", 1)
    finally:
        srv.close()
    exc = ei.value
    assert exc.code == code and str(exc) == code
    assert exc.__cause__ is None and exc.__suppress_context__  # the smtplib exception (it quotes the server text) is dropped


def test_connect_failure_and_timeout_tokens(monkeypatch):
    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: (_ for _ in ()).throw(ConnectionRefusedError("refused smtp.example.com")))
    with pytest.raises(DeliveryError) as ei:
        deliver.send_email(cfg(), body_with(), "en", 1)
    assert ei.value.code == "connect_error"
    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(DeliveryError) as ei:
        deliver.send_email(cfg(), body_with(), "en", 1)
    assert ei.value.code == "timeout"


# --- webhook ------------------------------------------------------------------------------------------

def test_webhook_flavor_by_host():
    assert webhook_flavor(DISCORD) == "discord"
    assert webhook_flavor("https://discordapp.com/api/webhooks/1/x") == "discord"
    assert webhook_flavor("https://ptb.discord.com/api/webhooks/1/x") == "discord"
    assert webhook_flavor("https://evildiscord.com/x") == "generic"
    assert webhook_flavor(SLACK) == "slack"
    assert webhook_flavor(WEBHOOK) == "generic"


def test_webhook_payload_keys_per_platform():
    assert webhook_payload(DISCORD, "hi <x>") == {"content": "hi <x>", "allowed_mentions": {"parse": []}}
    assert webhook_payload(SLACK, "a & <b>") == {"text": "a &amp; &lt;b&gt;"}
    assert webhook_payload(WEBHOOK, "hi") == {"content": "hi", "text": "hi"}


def test_webhook_message_content_and_link_last():
    s = cfg()
    message = build_webhook_message(s, body_with(2), "en", 7)
    lines = message.split("\n")
    assert lines[0].startswith("Sounding digest  2026-10-01 07:00 - 2026-10-02 07:00")
    assert "! LLM is disabled" in message
    assert "* Encoding choice <b>for</b> the draft 1 - Authors converge on option B" in message
    assert "https://digest.example.com/conversations/2" in message
    assert "Procedural updates: 1, related articles: 1" in message
    assert lines[-1] == "https://digest.example.com/digests/7"
    assert "javascript" not in message


def test_webhook_message_is_capped_and_keeps_the_link():
    body = body_with(80, subject="A very long subject " * 10, status_line="A very long status line " * 20)
    body["health"] = [{"kind": "job_failed", "detail": "fetch: " + "x" * 600}]
    message = build_webhook_message(cfg(), body, "en", 12)
    assert len(message) <= 2000 and len(message) <= deliver.WEBHOOK_LIMIT
    assert message.endswith("https://digest.example.com/digests/12")
    assert "* A very long subject" in message and "... +" in message  # truncated cleanly, with a count of what is left
    assert message.count("\n* ") + message.startswith("* ") < 80
    # even a huge health section keeps the link last
    body["health"] = [{"kind": "job_failed", "detail": "y" * 5000}] * 30
    m2 = build_webhook_message(cfg(), body, "en", 12)
    assert len(m2) <= deliver.WEBHOOK_LIMIT and m2.endswith("/digests/12")


def test_webhook_message_japanese_and_quiet():
    body = body_with(0)
    body.update(quiet=True, events=[], items=[], language="ja")
    body["counts"] = {}
    m = build_webhook_message(cfg(), body, "ja", 2)
    assert "Sounding ダイジェスト" in m and "動きがありませんでした" in m and m.endswith("/digests/2")


def test_quiet_without_successful_fetch_is_not_called_normal_in_email_and_webhook():
    body = body_with(0)
    body.update(quiet=True, events=[], items=[], health=[{"kind": "sources_not_fetched", "detail": "2"}])
    body["counts"] = {"sources_not_fetched": 2}
    m = build_webhook_message(cfg(), body, "en", 3)
    assert "2 source(s) had no successful fetch" in m and "may be missing activity" in m and "ran normally" not in m
    em = build_email(cfg(), body, "ja", 3)
    plain = em.get_body(preferencelist=("plain",)).get_content()
    html_part = em.get_body(preferencelist=("html",)).get_content()
    for part in (plain, html_part):
        assert "取りこぼしている可能性" in part and "2 件の情報源" in part and "正常に動いています" not in part


@pytest.mark.parametrize("url,keys", [
    (DISCORD, {"content", "allowed_mentions"}), (SLACK, {"text"}), (WEBHOOK, {"content", "text"}),
])
def test_send_webhook_posts_json_once(monkeypatch, url, keys):
    h = use_hook(monkeypatch, 204)
    deliver.send_webhook(cfg(webhook_url=url), body_with(), "en", 5)
    assert h.n == 1 and str(h.requests[0].url) == url and h.requests[0].method == "POST"
    assert h.requests[0].headers["content-type"].startswith("application/json")
    assert set(h.payload()) == keys


@pytest.mark.parametrize("response,code", [
    (404, "http_404"), (500, "http_500"), (302, "http_302"), (429, "http_429"),
    (httpx.ReadTimeout("slow " + WEBHOOK), "timeout"), (httpx.ConnectTimeout("t " + WEBHOOK), "timeout"),
    (httpx.ConnectError("no route to " + WEBHOOK), "connect_error"),
    (httpx.UnsupportedProtocol("bad " + WEBHOOK), "invalid_url"), (httpx.DecodingError("x " + WEBHOOK), "http_error"),
])
def test_send_webhook_failures_are_tokens_and_do_not_follow_redirects(monkeypatch, response, code):
    h = use_hook(monkeypatch, response)
    with pytest.raises(DeliveryError) as ei:
        deliver.send_webhook(cfg(), body_with(), "en", 5)
    assert ei.value.code == code and "ZZHOOKTOKEN" not in str(ei.value) and ei.value.__cause__ is None
    assert h.n == 1  # a redirect is a failure, not followed


# --- run_digest: sent once, retry, limit ---------------------------------------------------------------

def webhook_cfg(**kw):
    return cfg(delivery_channels="web,webhook,atom", **kw)


def run(sf, settings, now=NOW, **kw):
    return jobs.run_digest(sf, settings, profile=prof(), now=now, **kw)


def test_quiet_day_digest_is_delivered_and_a_rerun_sends_nothing_twice(session, sf, hook, smtp):
    s = cfg()
    rep = run(sf, s)
    assert rep.body["quiet"] is True
    assert rep.delivery == "email=sent webhook=sent"
    assert hook.n == 1 and len(smtp.messages) == 1
    again = run(sf, s)
    assert again.rebuilt and again.delivery == "email=already_sent webhook=already_sent"
    assert hook.n == 1 and len(smtp.messages) == 1
    r = rows(session)
    assert {k[1]: (v.status, v.attempts, v.error) for k, v in r.items()} == {"email": ("sent", 1, None), "webhook": ("sent", 1, None)}
    assert all(v.last_attempt_at is not None for v in r.values())
    run_row = session.scalars(select(JobRun).where(JobRun.job == "digest").order_by(JobRun.id.desc())).first()
    assert run_row.status == "ok" and run_row.counts["delivery"] == again.delivery


def test_real_digest_email_has_summary_and_link_but_no_message_body(session, sf, smtp):
    wg = mksrc(session, "ietf_mail", "sidrops")
    it = msg(session, wg, "[sidrops] ASPA verification", body=BODY_MARKER)
    add_state(session, it.conversation_id, status_line="WGLC in progress")
    rep = run(sf, cfg(delivery_channels="email"))
    assert rep.delivery == "email=sent" and rep.body["conversations"]
    got = smtp.parsed()
    plain = got.get_body(preferencelist=("plain",)).get_content()
    html_part = got.get_body(preferencelist=("html",)).get_content()
    assert "[sidrops] ASPA verification" in plain and "WGLC in progress" in plain
    assert f"https://digest.example.com/conversations/{it.conversation_id}" in plain
    assert "ZZBODYMARKER" not in plain and "ZZBODYMARKER" not in html_part
    assert TO not in smtp.messages[0].decode().split("\r\n\r\n", 1)[1]  # no address in the body either


def test_failure_then_retry_on_the_next_run_then_success(session, sf, monkeypatch):
    h = use_hook(monkeypatch, 404, 204)
    s = webhook_cfg()
    first = run(sf, s)
    assert first.delivery == "webhook=failed(http_404)"
    r = rows(session)[(first.digest_id, "webhook")]
    assert (r.status, r.attempts, r.error) == ("failed", 1, "http_404")
    assert session.scalars(select(JobRun).where(JobRun.job == "digest")).one().status == "ok"  # the job itself did not fail
    second = run(sf, s)  # same period: rebuilt in place, retried
    assert second.digest_id == first.digest_id and second.delivery == "webhook=sent"
    r = rows(session)[(first.digest_id, "webhook")]
    assert (r.status, r.attempts, r.error) == ("sent", 2, None) and h.n == 2
    run(sf, s)
    assert h.n == 2  # not a third time


def test_earlier_digest_is_retried_by_the_next_digest_run(session, sf, monkeypatch):
    h = use_hook(monkeypatch, 500, 204)
    s = webhook_cfg()
    a = run(sf, s)
    assert a.delivery == "webhook=failed(http_500)"
    b = run(sf, s, now=NOW + timedelta(days=1))
    assert b.digest_id != a.digest_id
    assert b.delivery == f"webhook=sent; retried digest {a.digest_id}: webhook=sent"
    r = rows(session)
    assert r[(a.digest_id, "webhook")].status == "sent" and r[(a.digest_id, "webhook")].attempts == 2
    assert r[(b.digest_id, "webhook")].attempts == 1 and h.n == 3


def test_retry_limit_is_two_attempts_and_a_window(session, sf, monkeypatch):
    h = use_hook(monkeypatch, 500)
    s = webhook_cfg()
    a = run(sf, s)
    run(sf, s, now=NOW + timedelta(days=1))  # A retried: attempts 2, fails again
    assert rows(session)[(a.digest_id, "webhook")].attempts == 2 and h.n == 3
    run(sf, s, now=NOW + timedelta(days=2))  # A is not tried again; B (attempts 1) is, C is new
    r = rows(session)
    assert r[(a.digest_id, "webhook")].attempts == 2 and r[(a.digest_id, "webhook")].status == "failed"
    assert [d.attempts for k, d in sorted(r.items())] == [2, 2, 1]
    assert h.n == 3 + 2
    # an automatic call on a given-up delivery reports it and sends nothing
    before = h.n
    assert deliver_digest(sf, s, a.digest_id) == "webhook=gave_up(http_500)"
    assert h.n == before
    # a digest that ended more than the window ago is not retried by a later run
    old = mkdigest(session, days_ago=30)
    session.add(Delivery(digest_id=old.id, channel="webhook", status="failed", attempts=1, error="timeout"))
    session.commit()
    run(sf, s, now=NOW + timedelta(days=3))
    assert rows(session)[(old.id, "webhook")].attempts == 1


@pytest.mark.parametrize("first", [httpx.ConnectError("refused " + WEBHOOK), 429, 502, 503, 504])
def test_transient_error_is_tried_once_more_in_the_same_run(session, sf, monkeypatch, no_pause, caplog, first):
    h = use_hook(monkeypatch, first, 204)
    rep = run(sf, webhook_cfg())
    assert rep.delivery == "webhook=sent" and h.n == 2 and no_pause == [deliver.TRANSIENT_RETRY_SECONDS]
    r = rows(session)[(rep.digest_id, "webhook")]
    assert (r.status, r.attempts, r.error) == ("sent", 1, None)  # both tries are one attempt
    assert any("trying once more" in m for m in caplog.messages) and not any("ZZHOOKTOKEN" in m for m in caplog.messages)


def test_transient_error_twice_is_one_failed_attempt_and_retried_next_run(session, sf, monkeypatch, no_pause):
    h = use_hook(monkeypatch, 503, 503, 204)
    s = webhook_cfg()
    first = run(sf, s)
    assert first.delivery == "webhook=failed(http_503)" and h.n == 2 and len(no_pause) == 1
    assert rows(session)[(first.digest_id, "webhook")].attempts == 1
    second = run(sf, s)
    assert second.delivery == "webhook=sent" and h.n == 3


@pytest.mark.parametrize("status,header,pause", [
    (429, "30", 30),            # honoured
    (503, "45", 45),
    (429, "3600", deliver.RETRY_AFTER_MAX_SECONDS),  # a long ask is capped, not waited out
    (503, "2", deliver.TRANSIENT_RETRY_SECONDS),     # never sooner than the usual pause
    (429, "soon", deliver.TRANSIENT_RETRY_SECONDS),  # unreadable: the usual pause
    (429, "", deliver.TRANSIENT_RETRY_SECONDS),
])
def test_retry_after_sets_the_in_run_pause_within_bounds(session, sf, monkeypatch, no_pause, status, header, pause):
    h = use_hook(monkeypatch, (status, {"Retry-After": header}), 204)
    rep = run(sf, webhook_cfg())
    assert rep.delivery == "webhook=sent" and h.n == 2 and no_pause == [pause]
    assert rows(session)[(rep.digest_id, "webhook")].attempts == 1


def test_retry_after_as_http_date_is_honoured(session, sf, monkeypatch, no_pause):
    h = use_hook(monkeypatch, (503, {"Retry-After": formatdate(time.time() + 40, usegmt=True)}), 204)
    rep = run(sf, webhook_cfg())
    assert rep.delivery == "webhook=sent" and h.n == 2 and len(no_pause) == 1 and 30 <= no_pause[0] <= 40


@pytest.mark.parametrize("status,tries,pauses", [(502, 2, [deliver.TRANSIENT_RETRY_SECONDS]), (500, 1, [])])
def test_retry_after_is_ignored_on_statuses_other_than_429_and_503(session, sf, monkeypatch, no_pause, status, tries, pauses):
    h = use_hook(monkeypatch, (status, {"Retry-After": "50"}), 204)
    run(sf, webhook_cfg())
    assert h.n == tries and no_pause == pauses  # a 500 is still not retried in the same run


def test_parse_retry_after():
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    assert deliver.parse_retry_after("120", now) == 120
    assert deliver.parse_retry_after(" 0 ", now) == 0
    assert deliver.parse_retry_after("Sat, 02 Jan 2027 12:01:30 GMT", now) == 90
    assert deliver.parse_retry_after("Sat, 02 Jan 2027 11:00:00 GMT", now) == 0  # in the past
    for bad in (None, "", "-5", "1.5", "²", "tomorrow", "Sat, 99 Foo 2027"):
        assert deliver.parse_retry_after(bad, now) is None


@pytest.mark.parametrize("first,code", [(500, "http_500"), (404, "http_404"), (httpx.ReadTimeout("slow"), "timeout")])
def test_errors_that_may_have_landed_or_are_permanent_are_not_retried_in_the_same_run(session, sf, monkeypatch, no_pause, first, code):
    h = use_hook(monkeypatch, first, 204)
    rep = run(sf, webhook_cfg())
    assert rep.delivery == f"webhook=failed({code})" and h.n == 1 and no_pause == []


def test_smtp_auth_failure_is_not_retried_in_the_run_and_gives_up_after_the_limit(session, sf, monkeypatch, no_pause, caplog):
    """Wrong SMTP credentials are a setting, not a passing fault: no in-run retry (unlike connect_error), one retry on
    the next run (the operator may have fixed .env meanwhile), then no more automatic tries; status names the cause."""
    srv = FakeSMTP(auth_ok=False)
    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: NoTLSSMTP("127.0.0.1", srv.port, timeout=5))
    s = cfg(delivery_channels="web,email,atom")
    try:
        first = run(sf, s)
        assert first.delivery == "email=failed(smtp_auth_failed)"
        assert len(srv.auth) == 1 and no_pause == [] and srv.messages == []  # one login, no pause, nothing sent
        second = run(sf, s, now=NOW + timedelta(days=1))  # the first digest once more, plus the new digest
        assert second.delivery == f"email=failed(smtp_auth_failed); retried digest {first.digest_id}: email=failed(smtp_auth_failed)"
        assert len(srv.auth) == 3 and no_pause == [] and srv.messages == []
        run(sf, s, now=NOW + timedelta(days=2))  # the first digest is not tried again; the second once more; a new one
        assert len(srv.auth) == 5
    finally:
        srv.close()
    r = rows(session)
    assert (r[(first.digest_id, "email")].status, r[(first.digest_id, "email")].attempts) == ("failed", 2)
    assert all(d.error == "smtp_auth_failed" for d in r.values())
    assert not any("trying once more" in m for m in caplog.messages)
    assert any("smtp_auth_failed" in m and "no more automatic retries" in m for m in caplog.messages)
    out = format_status(session, s)
    assert "error=smtp_auth_failed" in out and "no more automatic retries" in out
    for secret in SECRETS:
        assert secret not in out and secret not in caplog.text


def test_smtp_connect_failure_is_tried_once_more_in_the_same_run(session, sf, smtp, monkeypatch, no_pause):
    """The contrast: a refused connection reached no server, so the same run tries once more and the digest lands."""
    opener = deliver._open_smtp  # the `smtp` fixture's opener (it talks to the fake server)
    calls = iter([ConnectionRefusedError("refused smtp.example.com")])

    def flaky(*a):
        err = next(calls, None)
        if err is not None:
            raise err
        return opener(*a)

    monkeypatch.setattr(deliver, "_open_smtp", flaky)
    rep = run(sf, cfg(delivery_channels="web,email,atom"))
    assert rep.delivery == "email=sent" and len(smtp.messages) == 1 and no_pause == [deliver.TRANSIENT_RETRY_SECONDS]
    assert rows(session)[(rep.digest_id, "email")].attempts == 1


def test_a_channel_being_sent_elsewhere_is_not_sent_again(session, sf, hook, capsys, cli_env):
    """Another process (e.g. the worker's digest job) holds the row while it sends: this one sends nothing."""
    d = mkdigest(session)
    session.add(Delivery(digest_id=d.id, channel="webhook", status="failed", attempts=1, error="http_500"))
    session.commit()
    s = webhook_cfg()
    holder = sf()
    try:
        holder.execute(select(Delivery).where(Delivery.digest_id == d.id).with_for_update())  # the other sender
        assert deliver_digest(sf, s, d.id) == "webhook=in_progress"
        assert jobs.retry_failed(sf, s, mkdigest(session, days_ago=-1).id) == [f"digest {d.id}: webhook=in_progress"]
        assert main(["deliver", "--digest", str(d.id), "--force"]) == 1
        assert "webhook=in_progress" in capsys.readouterr().out
        assert hook.n == 0
    finally:
        holder.rollback()
        holder.close()
    r = rows(session)[(d.id, "webhook")]
    assert (r.status, r.attempts) == ("failed", 1)  # untouched
    assert deliver_digest(sf, s, d.id) == "webhook=sent" and hook.n == 1  # once the lock is gone it is sent


def test_concurrent_senders_send_a_new_channel_once(session, sf, monkeypatch):
    """Two threads deliver the same digest at once; the slow receiver keeps the first one inside the send."""
    d = mkdigest(session)
    s = webhook_cfg()
    entered, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow_sender(*a):
        calls.append(1)
        entered.set()
        release.wait(10)

    monkeypatch.setitem(deliver.SENDERS, "webhook", slow_sender)
    results: list[str] = []
    t = threading.Thread(target=lambda: results.append(deliver_digest(sf, s, d.id)))
    t.start()
    assert entered.wait(10)
    second = deliver_digest(sf, s, d.id)
    release.set()
    t.join(10)
    assert second == "webhook=in_progress" and results == ["webhook=sent"] and len(calls) == 1
    assert deliver_digest(sf, s, d.id) == "webhook=already_sent" and len(calls) == 1


def test_channels_are_independent(session, sf, smtp, monkeypatch):
    use_hook(monkeypatch, 500)
    rep = run(sf, cfg())
    assert rep.delivery == "email=sent webhook=failed(http_500)"
    assert len(smtp.messages) == 1
    again = run(sf, cfg())
    assert again.delivery == "email=already_sent webhook=failed(http_500)"  # only the failed one is retried
    assert len(smtp.messages) == 1


def test_not_configured_is_recorded_per_channel_and_does_not_fail_the_job(session, sf, hook):
    s = cfg(webhook_url="https://example.com/change-me-webhook", smtp_host="", digest_to="change-me")
    rep = run(sf, s)
    assert rep.status == "ok" and rep.delivery == "email=failed(not_configured) webhook=failed(not_configured)"
    r = rows(session)
    assert {(v.status, v.error, v.attempts) for v in r.values()} == {("failed", "not_configured", 1)}
    assert hook.n == 0
    # only the broken channel is affected
    ok = run(sf, cfg(smtp_host=""), now=NOW + timedelta(days=1))
    assert "webhook=sent" in ok.delivery and "email=failed(not_configured)" in ok.delivery


def test_unexpected_exception_in_a_sender_is_contained(session, sf, monkeypatch):
    monkeypatch.setitem(deliver.SENDERS, "webhook", lambda *a: (_ for _ in ()).throw(RuntimeError("boom " + WEBHOOK)))
    rep = run(sf, webhook_cfg())
    assert rep.status == "ok" and rep.delivery == "webhook=failed(error)"


def test_no_sending_channel_enabled(session, sf):
    rep = run(sf, base_settings())
    assert rep.delivery == jobs.NO_CHANNELS and rows(session) == {}


def test_deliver_false_sends_nothing(session, sf, hook, smtp):
    rep = run(sf, cfg(), deliver=False)
    assert rep.delivery is None and hook.n == 0 and smtp.messages == [] and rows(session) == {}


def test_rebuild_does_not_reset_deliveries(session, sf, hook):
    s = webhook_cfg()
    a = run(sf, s)
    run(sf, s, now=NOW + timedelta(hours=1))
    assert rows(session)[(a.digest_id, "webhook")].attempts == 1 and hook.n == 1


def test_a_failed_build_then_a_rerun_resends_nothing_and_repeats_no_item(session, sf, hook, smtp, monkeypatch):
    """Digest A is sent; the build of the next period B fails half way and is run again. B starts where A ended, so
    nothing of A reappears in B, A is not sent again, and B is sent once."""
    from sounding import digest as dg
    from test_select import post

    wg = mksrc(session, "ietf_mail", "sidrops")
    feed = mksrc(session, "rss", "https://blog.example.com/feed")
    msg(session, wg, "[sidrops] thread of period A")
    post(session, feed, "RPKI article of period A")
    p, s = prof(keywords={"include": ["rpki"]}), cfg()
    a = jobs.run_digest(sf, s, profile=p, now=NOW)
    assert a.delivery == "email=sent webhook=sent" and hook.n == 1 and len(smtp.messages) == 1

    msg(session, wg, "[sidrops] thread of period B", hours=12)
    post(session, feed, "RPKI article of period B", fetched_hours=12)
    real_select = dg.select_for_digest

    def fail_after_selecting(*args, **kw):
        real_select(*args, **kw)  # selections are written, then the build dies
        raise RuntimeError("build crashed")

    monkeypatch.setattr(dg, "select_for_digest", fail_after_selecting)
    with pytest.raises(RuntimeError):
        jobs.run_digest(sf, s, profile=p, now=NOW + timedelta(days=1))
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(Digest)) == 1  # the half-built B was removed
    monkeypatch.setattr(dg, "select_for_digest", real_select)

    b = jobs.run_digest(sf, s, profile=p, now=NOW + timedelta(days=1))
    assert b.digest_id != a.digest_id and not b.rebuilt
    assert [c["subject"] for c in b.body["conversations"]] == ["[sidrops] thread of period B"]
    assert [i["title"] for i in b.body["items"]] == ["RPKI article of period B"]
    assert b.delivery == "email=sent webhook=sent"  # A is not retried: it was sent
    assert hook.n == 2 and len(smtp.messages) == 2
    again = jobs.run_digest(sf, s, profile=p, now=NOW + timedelta(days=1, hours=1))
    assert again.rebuilt and again.delivery == "email=already_sent webhook=already_sent"
    assert hook.n == 2 and len(smtp.messages) == 2
    assert {(k[1], v.status, v.attempts) for k, v in rows(session).items()} == {
        ("email", "sent", 1), ("webhook", "sent", 1),
    }


def test_a_crash_after_one_channel_was_sent_resends_only_the_other(session, sf, hook, smtp, monkeypatch):
    """The delivery step dies after the email went out but before the webhook was sent (an error outside the
    sender, so it is not recorded as a failed attempt). The rerun sends the webhook and not the email again."""
    real_config_error = deliver.config_error

    def crash_on_webhook(settings, channel):
        if channel == "webhook":
            raise RuntimeError("worker lost its database connection")
        return real_config_error(settings, channel)

    monkeypatch.setattr(deliver, "config_error", crash_on_webhook)
    first = run(sf, cfg())
    assert first.status == "ok" and first.delivery == "error(RuntimeError)"
    assert len(smtp.messages) == 1 and hook.n == 0
    r = rows(session)
    assert (r[(first.digest_id, "email")].status, r[(first.digest_id, "email")].attempts) == ("sent", 1)
    assert (r[(first.digest_id, "webhook")].status, r[(first.digest_id, "webhook")].attempts) == ("pending", 0)

    monkeypatch.setattr(deliver, "config_error", real_config_error)
    again = run(sf, cfg())
    assert again.digest_id == first.digest_id and again.delivery == "email=already_sent webhook=sent"
    assert len(smtp.messages) == 1 and hook.n == 1


# --- a destination changed or a channel disabled between runs ------------------------------------------
# The destination is never stored (a delivery row has only the channel): every send reads the settings it is given,
# so after `.env` changes and the worker is recreated, the next digest and the retry of an earlier one both use the
# new value, and a channel taken out of DELIVERY_CHANNELS is neither sent nor retried.

NEW_WEBHOOK = "https://example.com/webhook/ZZNEWHOOK-19c2"


def test_a_changed_webhook_url_is_used_by_the_next_digest_and_by_the_retry(session, sf, monkeypatch):
    h = use_hook(monkeypatch, 500, 204)
    a = run(sf, webhook_cfg())
    assert a.delivery == "webhook=failed(http_500)"
    b = run(sf, webhook_cfg(webhook_url=NEW_WEBHOOK), now=NOW + timedelta(days=1))
    assert b.delivery == f"webhook=sent; retried digest {a.digest_id}: webhook=sent"
    assert [str(r.url) for r in h.requests] == [WEBHOOK, NEW_WEBHOOK, NEW_WEBHOOK]  # nothing more to the old URL


def test_a_changed_email_recipient_gets_the_next_digest_and_the_old_one_nothing(session, sf, smtp):
    old, new = "old@example.com", "new@example.com"
    assert run(sf, cfg(delivery_channels="email", digest_to=old)).delivery == "email=sent"
    assert run(sf, cfg(delivery_channels="email", digest_to=new), now=NOW + timedelta(days=1)).delivery == "email=sent"
    assert len(smtp.messages) == 2 and smtp.parsed(-1)["To"] == new
    assert [old in r for r in smtp.rcpts] == [True, False] and new in smtp.rcpts[1]


@pytest.mark.parametrize("still_enabled", ["web,email,atom", "web,atom"])
def test_a_disabled_channel_is_not_sent_nor_is_its_earlier_failure_retried(session, sf, monkeypatch, smtp, still_enabled):
    h = use_hook(monkeypatch, 500)
    a = run(sf, cfg(delivery_channels="web,email,webhook,atom"))
    assert a.delivery == "email=sent webhook=failed(http_500)" and h.n == 1
    s = cfg(delivery_channels=still_enabled)
    b = run(sf, s, now=NOW + timedelta(days=1))
    assert b.delivery == ("email=sent" if "email" in still_enabled else jobs.NO_CHANNELS)
    assert h.n == 1  # neither the new digest nor the retry of the earlier one went to the webhook
    r = rows(session)
    assert (r[(a.digest_id, "webhook")].status, r[(a.digest_id, "webhook")].attempts) == ("failed", 1)
    assert (b.digest_id, "webhook") not in r
    # an automatic call for the disabled channel sends nothing either
    assert deliver_digest(sf, s, a.digest_id, channels={"webhook"}) == deliver.NO_CHANNELS and h.n == 1


def test_a_webhook_url_emptied_while_still_enabled_sends_nothing(session, sf, hook):
    rep = run(sf, webhook_cfg(webhook_url=""))
    assert rep.delivery == "webhook=failed(not_configured)" and hook.n == 0


# --- CLI ---------------------------------------------------------------------------------------------

@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    profile = tmp_path / "profile.yaml"
    profile.write_text("ietf:\n  working_groups: [sidrops]\nprofile:\n  language: en\n")
    for k, v in {
        "PROFILE_PATH": str(profile), "LLM_PROVIDER": "none", "PUBLIC_BASE_URL": "https://digest.example.com",
        "DELIVERY_CHANNELS": "web,webhook,atom", "WEBHOOK_URL": WEBHOOK,
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_cli_digest_prints_delivery_and_no_deliver_sends_nothing(session, sf, cli_env, monkeypatch, capsys):
    h = use_hook(monkeypatch, 204)
    assert main(["digest", "--once", "--no-deliver"]) == 0
    out = capsys.readouterr().out
    assert "delivery:" not in out and h.n == 0 and rows(session) == {}
    assert main(["digest", "--once"]) == 0
    out = capsys.readouterr().out
    assert "delivery: webhook=sent" in out and h.n == 1
    assert WEBHOOK not in out and "ZZHOOKTOKEN" not in out


def test_cli_deliver_manual_resend(session, sf, cli_env, monkeypatch, capsys):
    h = use_hook(monkeypatch, 500, 500, 500, 204, 204)
    assert main(["digest", "--once"]) == 0
    capsys.readouterr()
    assert main(["digest", "--once"]) == 0  # second attempt (the retry) also fails
    capsys.readouterr()
    r = rows(session)[(1, "webhook")]
    assert (r.status, r.attempts) == ("failed", 2) and h.n == 2
    # the automatic limit is reached, but a person can still resend
    assert main(["deliver", "--digest", "1"]) == 1  # 500 again -> exit 1, error shown as a token
    out = capsys.readouterr().out
    assert "delivery: webhook=failed(http_500)" in out and h.n == 3
    assert main(["deliver", "--digest", "1", "--channel", "webhook"]) == 0
    assert "delivery: webhook=sent" in capsys.readouterr().out and rows(session)[(1, "webhook")].attempts == 4
    # sent channels are skipped unless --force
    assert main(["deliver", "--digest", "1"]) == 0
    assert "webhook=already_sent" in capsys.readouterr().out and h.n == 4
    assert main(["deliver", "--digest", "1", "--force"]) == 0
    assert "webhook=sent" in capsys.readouterr().out and h.n == 5
    # errors
    assert main(["deliver", "--digest", "99"]) == 1
    assert "no such digest" in capsys.readouterr().err
    assert main(["deliver", "--digest", "1", "--channel", "email"]) == 1  # not in DELIVERY_CHANNELS
    assert "not enabled" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["deliver", "--digest", "1", "--channel", "atom"])
    with pytest.raises(SystemExit):
        main(["deliver"])


def test_cli_deliver_after_env_change_uses_the_new_webhook_url_and_refuses_a_disabled_channel(session, sf, cli_env, monkeypatch, capsys):
    """A new process (a recreated worker, or `docker compose exec ... deliver`) reads the changed environment."""
    h = use_hook(monkeypatch, 500, 204)
    assert main(["digest", "--once"]) == 0
    capsys.readouterr()
    monkeypatch.setenv("WEBHOOK_URL", NEW_WEBHOOK)
    get_settings.cache_clear()
    assert main(["deliver", "--digest", "1"]) == 0
    out = capsys.readouterr().out
    assert "webhook=sent" in out and NEW_WEBHOOK not in out
    assert [str(r.url) for r in h.requests] == [WEBHOOK, NEW_WEBHOOK]
    monkeypatch.setenv("DELIVERY_CHANNELS", "web,atom")
    get_settings.cache_clear()
    assert main(["deliver", "--digest", "1", "--channel", "webhook", "--force"]) == 1
    assert "not enabled" in capsys.readouterr().err and h.n == 2


class LocalReceiver:
    """A real HTTP server on 127.0.0.1 that records each POST and answers from ``statuses`` (the last repeats)."""

    def __init__(self, *statuses: int, tls: tuple[str, str] | None = None) -> None:
        """``tls`` is (certificate chain file, key file): the receiver then speaks HTTPS only."""
        import http.server

        self.statuses = list(statuses) or [204]
        self.posts: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.posts.append({"path": self.path, "type": self.headers.get("Content-Type"), "json": json.loads(raw)})
                code = outer.statuses.pop(0) if len(outer.statuses) > 1 else outer.statuses[0]
                self.send_response(code)
                if code in (301, 302, 307, 308):
                    self.send_header("Location", f"http://127.0.0.1:{outer.port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a) -> None:
                pass

        # With TLS the handshake runs in accept(); a client that refuses the certificate makes accept() raise an
        # SSLError (an OSError), which socketserver drops quietly. Such a client never gets to POST.
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        scheme = "http"
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*tls)
            self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
            scheme = "https"
        self.url = f"{scheme}://127.0.0.1:{self.port}/hook/ZZLOCALTOKEN-77c1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver(cli_env, monkeypatch):
    """Points WEBHOOK_URL at a LocalReceiver; real httpx transport (no MockTransport), no proxy."""
    srv = LocalReceiver(500, 302, 204)
    monkeypatch.setattr(deliver, "HTTP_TRANSPORT", None)
    monkeypatch.setenv("WEBHOOK_URL", srv.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    get_settings.cache_clear()
    yield srv
    srv.close()


def test_real_webhook_to_a_local_receiver_lands_once_and_reruns_send_nothing(session, sf, receiver, capsys):
    """STATUS / spec phase 3 acceptance 6, automated: `digest --once` over real HTTP; failures are recorded,
    a redirect is not followed, it lands exactly once, and further runs (digest and deliver) send nothing."""
    assert main(["digest", "--once"]) == 0  # receiver answers 500
    out = capsys.readouterr().out
    assert "delivery: webhook=failed(http_500)" in out and len(receiver.posts) == 1
    assert main(["digest", "--once"]) == 0  # same period, rebuilt in place, retried: 302 is not followed
    assert "webhook=failed(http_302)" in capsys.readouterr().out and len(receiver.posts) == 2
    assert all(p["path"] == "/hook/ZZLOCALTOKEN-77c1" for p in receiver.posts)
    assert main(["digest", "--once"]) == 0  # the automatic limit (2 attempts) is reached: nothing is sent
    assert "webhook=gave_up(http_302)" in capsys.readouterr().out and len(receiver.posts) == 2

    assert main(["deliver", "--digest", "1"]) == 0  # a person resends; it lands (204)
    out = capsys.readouterr().out
    assert "delivery: webhook=sent" in out and len(receiver.posts) == 3
    got = receiver.posts[-1]
    assert got["type"] == "application/json" and set(got["json"]) == {"content", "text"}  # generic host: both keys
    assert got["json"]["content"] == got["json"]["text"] and got["json"]["content"].endswith("https://digest.example.com/digests/1")
    r = rows(session)[(1, "webhook")]
    assert (r.status, r.error) == ("sent", None)

    # idempotency: nothing more reaches the receiver
    assert main(["digest", "--once"]) == 0
    assert "webhook=already_sent" in capsys.readouterr().out
    assert main(["deliver", "--digest", "1"]) == 0
    assert "webhook=already_sent" in capsys.readouterr().out
    assert len(receiver.posts) == 3 and rows(session)[(1, "webhook")].attempts == r.attempts
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "delivery webhook: sent digest=1" in out and "ZZLOCALTOKEN" not in out


def test_real_webhook_unreachable_receiver_is_connect_error(session, sf, receiver, capsys):
    receiver.close()  # nothing listens on the port any more
    assert main(["digest", "--once"]) == 0
    out = capsys.readouterr().out
    assert "delivery: webhook=failed(connect_error)" in out and "ZZLOCALTOKEN" not in out


def _openssl(*args: str) -> None:
    r = subprocess.run(["openssl", *args], capture_output=True, text=True)
    assert r.returncode == 0, f"openssl {args[0]} failed: {r.stderr}"


def make_test_ca(d, *, leaf_san: str) -> dict[str, str]:
    """A throwaway CA and a server certificate signed by it, made with the openssl CLI (no new dependency).

    Returns paths: ``ca`` (the CA certificate, for SSL_CERT_FILE), ``cert`` and ``key`` (for the receiver)."""
    p = {k: str(d / f"{k}.pem") for k in ("ca", "ca_key", "cert", "key", "csr")}
    ca_ext, leaf_ext = d / "ca.ext", d / "leaf.ext"
    ca_ext.write_text(
        "[req]\ndistinguished_name=dn\n[dn]\n"
        "[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n"
    )
    leaf_ext.write_text(
        f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName={leaf_san}\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
    )
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", p["ca_key"], "-out", p["ca"], "-days", "2",
             "-subj", "/CN=Sounding test CA", "-config", str(ca_ext), "-extensions", "v3")
    _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", p["key"], "-out", p["csr"],
             "-subj", "/CN=sounding test receiver", "-config", str(ca_ext))
    _openssl("x509", "-req", "-in", p["csr"], "-CA", p["ca"], "-CAkey", p["ca_key"], "-CAcreateserial",
             "-out", p["cert"], "-days", "2", "-sha256", "-extfile", str(leaf_ext))
    return p


@pytest.fixture
def https_receiver(cli_env, monkeypatch, tmp_path):
    """Starts an HTTPS LocalReceiver whose certificate is valid for ``san`` and points WEBHOOK_URL at it.

    Nothing is trusted beyond the default store until a test sets SSL_CERT_FILE (httpx reads it per client)."""
    made: list[LocalReceiver] = []
    monkeypatch.setattr(deliver, "HTTP_TRANSPORT", None)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    def start(*statuses: int, san: str = "IP:127.0.0.1") -> tuple[LocalReceiver, dict[str, str]]:
        ca = make_test_ca(tmp_path, leaf_san=san)
        srv = LocalReceiver(*statuses, tls=(ca["cert"], ca["key"]))
        made.append(srv)
        monkeypatch.setenv("WEBHOOK_URL", srv.url)
        get_settings.cache_clear()
        return srv, ca

    yield start
    for srv in made:
        srv.close()


def test_https_webhook_with_an_untrusted_certificate_is_tls_error_and_never_posts(session, sf, https_receiver, capsys, no_pause, monkeypatch):
    """A self-made CA the worker does not trust: the handshake fails, nothing is posted, the token says `tls_error`
    (not `connect_error`), and it is not retried in the same run. Once the CA is trusted the next run sends it."""
    srv, ca = https_receiver(204)
    assert srv.url.startswith("https://127.0.0.1:")
    assert main(["digest", "--once"]) == 0
    out = capsys.readouterr().out
    assert "delivery: webhook=failed(tls_error)" in out and "ZZLOCALTOKEN" not in out
    assert srv.posts == [] and no_pause == []  # no in-run retry for a certificate
    r = rows(session)[(1, "webhook")]
    assert (r.status, r.attempts, r.error) == ("failed", 1, "tls_error")

    monkeypatch.setenv("SSL_CERT_FILE", ca["ca"])  # trust the test CA (httpx reads it for each new client)
    assert main(["digest", "--once"]) == 0  # the automatic retry (attempt 2) now verifies and lands
    assert "delivery: webhook=sent" in capsys.readouterr().out and len(srv.posts) == 1


def test_https_webhook_for_another_host_name_is_tls_error(session, sf, https_receiver, capsys, monkeypatch):
    """The CA is trusted but the certificate is for another name than the URL's host: still refused."""
    srv, ca = https_receiver(204, san="DNS:receiver.example.test")
    monkeypatch.setenv("SSL_CERT_FILE", ca["ca"])
    assert main(["digest", "--once"]) == 0
    assert "delivery: webhook=failed(tls_error)" in capsys.readouterr().out and srv.posts == []


def test_https_webhook_with_a_trusted_certificate_lands_once_and_reruns_send_nothing(session, sf, https_receiver, capsys, monkeypatch):
    """The HTTPS leg of acceptance 6: verified TLS to 127.0.0.1, a 503 retried once in the run, then exactly one
    delivery; reruns of `digest` and `deliver` (without --force) post nothing more."""
    srv, ca = https_receiver(503, 204)
    monkeypatch.setenv("SSL_CERT_FILE", ca["ca"])
    assert main(["digest", "--once"]) == 0
    assert "delivery: webhook=sent" in capsys.readouterr().out and len(srv.posts) == 2  # 503, then 204 in the same run
    got = srv.posts[-1]
    assert got["path"] == "/hook/ZZLOCALTOKEN-77c1" and got["type"] == "application/json"
    assert got["json"]["content"].endswith("https://digest.example.com/digests/1")
    assert rows(session)[(1, "webhook")].attempts == 1
    for argv in (["digest", "--once"], ["deliver", "--digest", "1"]):
        assert main(argv) == 0
        assert "webhook=already_sent" in capsys.readouterr().out
    assert len(srv.posts) == 2


def test_tls_error_is_not_mistaken_for_a_plain_connect_error():
    assert deliver._caused_by_tls(httpx.ConnectError("x")) is False
    try:
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLError as inner:
            raise httpx.ConnectError("wrapped") from inner
    except httpx.ConnectError as outer:
        assert deliver._caused_by_tls(outer) is True
    assert "tls_error" not in deliver.TRANSIENT_ERRORS


def test_cli_status_shows_delivery_state_without_secrets(session, sf):
    s = cfg(delivery_channels="web,email,webhook,atom")
    d = mkdigest(session)
    session.add_all([
        Delivery(digest_id=d.id, channel="webhook", status="failed", attempts=1, last_attempt_at=NOW, error="http_404"),
        Delivery(digest_id=d.id, channel="email", status="sent", attempts=1, last_attempt_at=NOW),
    ])
    session.commit()
    out = format_status(session, s)
    assert "delivery webhook: failed digest=" in out and "error=http_404" in out
    assert "no more automatic retries" not in out  # attempts=1: the next digest run still retries it
    assert "delivery email: sent digest=" in out
    assert "delivery web: in the database" in out and "delivery atom: in the database" in out
    for secret in SECRETS:
        assert secret not in out
    session.execute(text("TRUNCATE deliveries"))
    session.commit()
    assert "delivery email: (never)" in format_status(session, s)


def test_cli_status_lists_a_failure_hidden_behind_a_later_success(session, sf):
    """The per-channel line shows only the newest delivery; the failed list keeps an older failure in view."""
    s = cfg(delivery_channels="email,webhook")
    assert "failed deliveries: (none)" in format_status(session, s)
    old, newer = mkdigest(session, days_ago=1), mkdigest(session)
    session.add_all([
        Delivery(digest_id=old.id, channel="webhook", status="failed", attempts=2, last_attempt_at=NOW - timedelta(days=1), error="http_500"),
        Delivery(digest_id=old.id, channel="email", status="sent", attempts=1, last_attempt_at=NOW - timedelta(days=1)),
        Delivery(digest_id=newer.id, channel="webhook", status="sent", attempts=1, last_attempt_at=NOW),
        Delivery(digest_id=newer.id, channel="email", status="failed", attempts=1, last_attempt_at=NOW, error="smtp_timeout"),
    ])
    session.commit()
    lines = format_status(session, s).splitlines()
    assert any(line.startswith(f"delivery webhook: sent digest={newer.id} ") for line in lines)  # the old failure is not here
    start = lines.index("failed deliveries (newest first, up to 20):")
    listed = lines[start + 1:]
    assert len(listed) == 2  # sent rows are not listed; newest first
    assert listed[0].startswith(f"  email digest={newer.id} attempts=1 ") and listed[0].endswith("error=smtp_timeout")
    assert listed[1].startswith(f"  webhook digest={old.id} attempts=2 ") and listed[1].endswith(
        f"error=http_500 (no more automatic retries; resend: deliver --digest {old.id} --channel webhook)"
    )
    out = "\n".join(lines)
    for secret in SECRETS:
        assert secret not in out

    # Once resent, the row leaves the list (same row, status becomes sent)
    session.query(Delivery).filter_by(digest_id=old.id, channel="webhook").update({"status": "sent", "error": None, "attempts": 3})
    session.commit()
    listed = format_status(session, s).split("failed deliveries (newest first, up to 20):\n", 1)[1].splitlines()
    assert len(listed) == 1 and listed[0].startswith("  email ")


# --- secrets -----------------------------------------------------------------------------------------

def all_text_in_db(session) -> str:
    chunks = []
    tables = session.execute(text("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")).scalars().all()
    for t in tables:
        chunks += session.execute(text(f'SELECT x::text FROM "{t}" x')).scalars().all()  # noqa: S608 - names come from the catalog
    return "\n".join(chunks)


def test_secrets_never_appear_in_logs_db_errors_or_cli_output(session, sf, monkeypatch, caplog, capsys, tmp_path):
    caplog.set_level(logging.DEBUG)
    # webhook: the transport error carries the URL (as httpx's own messages can); a success is logged by httpx at INFO
    err = httpx.ConnectError("connect to " + WEBHOOK + " failed")
    h = use_hook(monkeypatch, err, err, 204)  # the in-run retry of connect_error fails too
    # email: the server answers with the user and the password in its error text
    srv = FakeSMTP(auth_ok=False)
    monkeypatch.setattr(deliver, "_open_smtp", lambda *a: NoTLSSMTP("127.0.0.1", srv.port, timeout=5))
    try:
        s = cfg()
        first = run(sf, s)
        assert first.delivery == "email=failed(smtp_auth_failed) webhook=failed(connect_error)"
        second = run(sf, s)  # the retry: the webhook now succeeds, which makes httpx log its request line
        assert "webhook=sent" in second.delivery
    finally:
        srv.close()
    assert h.n == 3
    assert main(["status"]) == 0
    out = capsys.readouterr()
    logs = caplog.text + "\n" + out.out + out.err
    db = all_text_in_db(session)
    for secret in SECRETS + [WEBHOOK.split("/")[-1]]:
        assert secret not in logs, secret
        assert secret not in db, secret
    assert "HTTP Request" not in caplog.text  # httpx's per-request INFO line (it prints the URL) is silenced
    last = session.scalars(select(JobRun).where(JobRun.job == "digest").order_by(JobRun.id.desc())).first()
    assert "smtp_auth_failed" in json.dumps(last.counts)


def test_secret_check_helper_would_catch_a_leak(session):
    session.add(JobRun(job="x", started_at=NOW, finished_at=NOW, status="failed", error=SMTP_PASSWORD))
    session.commit()
    assert SMTP_PASSWORD in all_text_in_db(session)


def test_digest_not_found_and_no_digest_means_no_rows(session, sf, hook):
    assert deliver_digest(sf, webhook_cfg(), 999) == "digest_not_found"
    assert session.scalar(select(func.count()).select_from(Delivery)) == 0 and hook.n == 0


def test_a_failed_delivery_is_logged_as_a_warning_and_a_sent_one_as_info(session, sf, monkeypatch, caplog):
    """Operators find failures with `docker compose logs | grep -E "WARNING|ERROR"` (docs/operations.md)."""
    caplog.set_level(logging.INFO, logger="sounding.deliver")
    use_hook(monkeypatch, 500, 204)
    d = mkdigest(session)
    assert deliver_digest(sf, webhook_cfg(), d.id) == "webhook=failed(http_500)"
    assert deliver_digest(sf, webhook_cfg(), d.id) == "webhook=sent"
    recs = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "sounding.deliver"]
    assert ("WARNING", f"digest {d.id}: webhook delivery failed (http_500), attempts=1") in recs
    assert ("INFO", f"digest {d.id}: webhook delivery sent") in recs
    assert WEBHOOK.split("/")[-1] not in caplog.text


def test_the_last_automatic_attempt_is_logged_as_an_error_and_shown_in_status(session, sf, monkeypatch, caplog):
    """The second failure must not look like the first: after it nothing retries the channel (docs/operations.md)."""
    caplog.set_level(logging.INFO, logger="sounding.deliver")
    h = use_hook(monkeypatch, 500)
    s = webhook_cfg()
    a = run(sf, s)
    run(sf, s, now=NOW + timedelta(days=1))  # A retried and failed again: attempts 2
    assert rows(session)[(a.digest_id, "webhook")].attempts == 2 and h.n == 3
    recs = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "sounding.deliver"]
    give_up = (
        "ERROR",
        f"digest {a.digest_id}: webhook delivery failed (http_500), attempts=2: no more automatic retries; "
        f"resend by hand: python -m sounding deliver --digest {a.digest_id} --channel webhook",
    )
    assert [r for r in recs if r[0] == "ERROR"] == [give_up]  # B (attempts 1) is only a WARNING
    assert ("WARNING", f"digest {a.digest_id}: webhook delivery failed (http_500), attempts=1") in recs
    assert WEBHOOK.split("/")[-1] not in caplog.text
    # status: A is the latest attempt only if it was tried last; make it so and read the line
    session.query(Delivery).filter(Delivery.digest_id != a.digest_id).delete()
    session.commit()
    out = format_status(session, s)
    assert (
        f"delivery webhook: failed digest={a.digest_id} attempts=2" in out
        and f"error=http_500 (no more automatic retries; resend: deliver --digest {a.digest_id} --channel webhook)" in out
    )


def test_a_failed_manual_resend_is_a_warning_not_a_give_up(session, sf, monkeypatch, caplog):
    """A person at the CLI sees the result and the exit code; the give-up ERROR is for the unattended worker."""
    caplog.set_level(logging.INFO, logger="sounding.deliver")
    use_hook(monkeypatch, 404, 404, 404)
    d = mkdigest(session)
    for _ in range(3):
        assert deliver_digest(sf, webhook_cfg(), d.id, honor_limit=False) == "webhook=failed(http_404)"
    levels = [r.levelname for r in caplog.records if r.name == "sounding.deliver" and "failed" in r.getMessage()]
    assert levels == ["WARNING", "WARNING", "WARNING"]


def test_unknown_channel_names_are_ignored_with_a_warning(session, sf, hook, caplog):
    d = mkdigest(session)
    assert deliver_digest(sf, cfg(delivery_channels="webhook,pigeon"), d.id) == "webhook=sent"
    assert "pigeon" in caplog.text

