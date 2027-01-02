from datetime import UTC, datetime
from pathlib import Path

import pytest

from sounding.cli import format_status, main
from sounding.version import app_version
from sounding.models import Item, JobRun, Source


def test_status_empty(session):
    out = format_status(session)
    assert "(none)" in out


def test_status_counts(session):
    s = Source(kind="rss", key="https://example.com/feed.xml")
    session.add(s)
    session.flush()
    now = datetime(2026, 11, 8, tzinfo=UTC)
    session.add(Item(source_id=s.id, external_id="1", title="t", published_at=now))
    session.add(JobRun(job="fetch", source_id=s.id, started_at=now, status="ok", counts={"new": 1}))
    session.flush()
    out = format_status(session)
    assert "rss https://example.com/feed.xml: items=1 conversations=0 events=0" in out
    assert "fetch source=" in out and "ok" in out


def test_migrate_and_status_commands(infra, capsys, monkeypatch):
    monkeypatch.setenv("SOUNDING_VERSION", "9.9.9")
    assert main(["migrate"]) == 0
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "migrated to head" in out and "recent job_runs:" in out
    assert "version 9.9.9\n" in out


def test_version_flag(capsys, monkeypatch):
    monkeypatch.setenv("SOUNDING_VERSION", "9.9.9")
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == "Sounding 9.9.9\n"


def test_version_defaults_to_repo_version_file(monkeypatch):
    """Without SOUNDING_VERSION it is the repo root VERSION (the single source, RELEASING.md)."""
    monkeypatch.delenv("SOUNDING_VERSION", raising=False)
    repo_version = (Path(__file__).resolve().parents[2] / "VERSION").read_text(encoding="utf-8").strip()
    assert app_version() == repo_version


def test_sources_and_fetch_commands(infra, session, tmp_path, monkeypatch, capsys):
    from fake_imap import FakeServer, make_mail

    from sounding import jobs
    from sounding.config import get_settings
    from sounding.sources.ietf_mail import IetfMailAdapter

    profile = tmp_path / "profile.yaml"
    profile.write_text("ietf:\n  working_groups: [sidrops]\n")
    monkeypatch.setenv("PROFILE_PATH", str(profile))
    get_settings.cache_clear()
    server = FakeServer()
    when = datetime.now(UTC)
    server.add_list("sidrops").add(make_mail("cli1@example.com", "CLI topic", when), when)
    monkeypatch.setattr(
        jobs, "default_adapters",
        lambda s: {"ietf_mail": IetfMailAdapter(s, client_factory=server.factory, sleep=lambda _: None)},
    )
    try:
        assert main(["fetch", "--once", "--source", "sidrops"]) == 0
        assert "ietf_mail sidrops: ok" in capsys.readouterr().out
        assert main(["fetch", "--once", "--source", "unknown"]) == 0
        assert "nothing to fetch" in capsys.readouterr().out
        assert main(["sources"]) == 0
        out = capsys.readouterr().out
        assert "ietf_mail sidrops enabled=yes" in out and "status=ok" in out
    finally:
        get_settings.cache_clear()


def test_retention_command(infra, session, capsys):
    assert main(["retention", "--once"]) == 0
    assert "retention: {'cleared': 0}" in capsys.readouterr().out
    assert main(["retention"]) == 2


def test_status_shows_llm_spend_and_budget(session):
    from decimal import Decimal

    from sounding.models import LlmCall

    session.add(LlmCall(purpose="p", provider="anthropic", model="claude-opus-5-5", tier="main", request_hash="h", status="ok", cost_usd=Decimal("0.123456")))
    session.add(LlmCall(purpose="p", provider="anthropic", model="claude-opus-5-5", tier="main", request_hash="h", status="reused"))
    session.commit()
    out = format_status(session)
    assert "llm today (" in out and "$0.1235 spent" in out and "budget $1.00" in out and "ok=1 failed=0 reused=1" in out


def test_status_shows_backup_age_and_stale(session):
    from datetime import timedelta

    from sounding.cli import format_last_backup

    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    assert format_last_backup(session, now) == "last backup: (none recorded) - take one on the host: scripts/backup.sh"
    assert "last backup: (none recorded)" in format_status(session)
    taken = now - timedelta(hours=9)
    session.add(JobRun(job="backup", started_at=taken, finished_at=taken, status="ok", counts={"snapshot": "20270102T030000Z"}))
    session.add(JobRun(job="backup", started_at=now - timedelta(hours=1), status="failed"))  # only ok rows count
    session.flush()
    assert format_last_backup(session, now) == "last backup: 2027-01-02T03:00+00:00 (9h00m ago) snapshot=20270102T030000Z"
    assert format_last_backup(session, taken + timedelta(hours=36)).startswith("last backup: 2027-01-02T03:00+00:00 (36h00m ago)")
    out = format_last_backup(session, taken + timedelta(days=3, hours=2))
    assert out.startswith("last backup: STALE - 2027-01-02T03:00+00:00 (3d2h ago) snapshot=20270102T030000Z, older than 36h00m.")
    assert "cron" in out and "BACKUP_DIR" in out


def test_backup_script_records_a_row_status_reads(session):
    """The insert scripts/backup.sh pipes to psql, built by the script's own printf, is a row format_last_backup reads."""
    import subprocess

    from sounding.cli import format_last_backup

    script = (Path(__file__).resolve().parents[2] / "scripts/backup.sh").read_text(encoding="utf-8")
    start = script.index('printf "insert into job_runs')
    end = script.index("|", script.index('"$started" "$stamp"'))
    build = script[start:end].replace("\\\n", " ")
    sql = subprocess.run(
        ["bash", "-c", "started=2027-01-02T03:00:05Z stamp=20270102T030005Z; " + build],
        check=True, capture_output=True, text=True,
    ).stdout
    session.connection().exec_driver_sql(sql)
    session.flush()
    now = datetime(2027, 1, 2, 4, 0, tzinfo=UTC)
    assert format_last_backup(session, now) == "last backup: 2027-01-02T03:00+00:00 (59m ago) snapshot=20270102T030005Z"
