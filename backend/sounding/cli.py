"""`python -m sounding <command>` (argparse; no extra dependency)."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sounding.config import Settings
from sounding.models import Conversation, Event, Item, JobRun, Source
from sounding.version import app_version

BACKEND_DIR = Path(__file__).resolve().parent.parent
RECENT_JOB_RUNS = 10
DIGEST_GRACE = timedelta(hours=1)  # time a scheduled digest run gets before `status` calls it overdue
BACKUP_STALE_AFTER = timedelta(hours=36)  # a daily backup (README) missed once: `status` calls the last one stale


def alembic_config():
    from alembic.config import Config

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def run_migrations() -> None:
    from alembic import command

    command.upgrade(alembic_config(), "head")


def cmd_migrate(_args: argparse.Namespace) -> int:
    run_migrations()
    print("migrated to head")
    return 0


def _counts(session: Session, model: type, column) -> dict[int, int]:
    rows = session.execute(select(column, func.count()).select_from(model).group_by(column)).all()
    return {row[0]: row[1] for row in rows}


def format_llm_status(session: Session, settings: Settings) -> str:
    from sounding.llm import calls_today, spend_today

    budget = settings.llm_daily_budget_usd
    limit = f"budget ${budget:.2f}" if budget > 0 else "budget unlimited"
    counts = calls_today(session, settings.tz)
    done = " ".join(f"{k}={counts.get(k, 0)}" for k in ("ok", "failed", "reused"))
    return f"llm today ({settings.tz}): ${spend_today(session, settings.tz):.4f} spent, {limit}, provider={settings.llm_provider}, calls {done}"


def format_status(session: Session, settings: Settings | None = None) -> str:
    from sounding.config import get_settings

    settings = settings or get_settings()
    lines = ["recent job_runs:"]
    runs = session.scalars(select(JobRun).order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(RECENT_JOB_RUNS)).all()
    if not runs:
        lines.append("  (none)")
    for run in runs:
        source = f" source={run.source_id}" if run.source_id is not None else ""
        counts = f" counts={run.counts}" if run.counts else ""
        error = f" error={run.error}" if run.error else ""
        lines.append(f"  {run.started_at.isoformat()} {run.job}{source} {run.status}{counts}{error}")

    lines.append("sources:")
    sources = session.scalars(select(Source).order_by(Source.kind, Source.key)).all()
    if not sources:
        lines.append("  (none)")
    items = _counts(session, Item, Item.source_id)
    conversations = _counts(session, Conversation, Conversation.source_id)
    events = _counts(session, Event, Event.source_id)
    for s in sources:
        lines.append(
            f"  {s.kind} {s.key}: items={items.get(s.id, 0)} conversations={conversations.get(s.id, 0)} "
            f"events={events.get(s.id, 0)}{'' if s.enabled else ' (disabled)'}"
        )
    lines.append(format_llm_status(session, settings))
    last = session.scalar(select(JobRun).where(JobRun.job == "summarize").order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1))
    if last is None:
        lines.append("last summarize: (never)")
    else:
        reason = f" error={last.error}" if last.error else ""
        lines.append(f"last summarize: {last.started_at.isoformat()} {last.status}{reason} counts={last.counts}")
    lines.append(format_last_digest(session))
    lines.append(format_digest_freshness(session, settings))
    lines.append(format_last_backup(session))
    lines += format_delivery_status(session, settings)  # last: ends with the list of failed deliveries
    return "\n".join(lines)


def format_last_backup(session: Session, now: datetime | None = None) -> str:
    """The newest snapshot ``scripts/backup.sh`` recorded (a ``job_runs`` row, job='backup'), its age, and STALE when
    it is older than ``BACKUP_STALE_AFTER``. The snapshots live on the host, so this is what the DB was told, not a
    look at ``BACKUP_DIR``."""
    run = session.scalar(
        select(JobRun).where(JobRun.job == "backup", JobRun.status == "ok").order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1)
    )
    if run is None:
        return "last backup: (none recorded) - take one on the host: scripts/backup.sh"
    now = now or datetime.now(UTC)
    age = now - run.started_at
    snap = (run.counts or {}).get("snapshot")
    detail = f"{run.started_at.isoformat(timespec='minutes')} ({_age(age)} ago){f' snapshot={snap}' if snap else ''}"
    if age <= BACKUP_STALE_AFTER:
        return f"last backup: {detail}"
    return (
        f"last backup: STALE - {detail}, older than {_age(BACKUP_STALE_AFTER)}. "
        "Is the backup cron running? Check its log for a line with ✗ and that BACKUP_DIR's disk is mounted"
    )


def _age(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h{minutes % 60:02d}m"
    return f"{minutes // (24 * 60)}d{minutes // 60 % 24}h"


def format_last_digest(session: Session, now: datetime | None = None) -> str:
    from sounding.models import Digest

    d = session.scalar(select(Digest).order_by(Digest.period_end.desc(), Digest.id.desc()).limit(1))
    if d is None:
        return "last digest: (never)"
    counts = (d.body_json or {}).get("counts", {})
    now = now or datetime.now(UTC)
    return (
        f"last digest: id={d.id} period={d.period_start.isoformat(timespec='minutes')}..{d.period_end.isoformat(timespec='minutes')} "
        f"language={d.language} conversations={counts.get('conversations', 0)} items={counts.get('items', 0)} "
        f"built={d.created_at.isoformat(timespec='minutes')} ({_age(now - d.created_at)} ago)"
    )


def format_digest_freshness(session: Session, settings: Settings, now: datetime | None = None) -> str:
    """Whether the digest of the latest scheduled period (``profile.digest.schedule``) exists, so a stopped worker
    or scheduler is visible. A run gets ``DIGEST_GRACE`` after its fire time before it counts as missing."""
    from sounding.digest import latest_fire_time
    from sounding.models import Digest
    from sounding.profile import ProfileError, load_profile

    now = now or datetime.now(UTC)
    try:
        schedule = load_profile(settings.profile_path).profile.digest.schedule
    except ProfileError:
        return "digest schedule: cannot check (profile error)"
    try:
        expected = latest_fire_time(schedule, settings.tz, now - DIGEST_GRACE).astimezone(UTC)
    except ValueError:
        return f"digest schedule: cannot check (schedule '{schedule}' did not fire in the last 8 days or is invalid)"
    last_end = session.scalar(select(func.max(Digest.period_end)))
    when = f"schedule '{schedule}' {settings.tz}"
    if last_end is not None and last_end >= expected:
        return f"digest schedule: up to date ({when})"
    if last_end is None:  # a new install may not have reached its first scheduled time: not called overdue
        return (
            f"digest schedule: no digest yet; the latest scheduled time was {expected.isoformat(timespec='minutes')} "
            f"({when}). If the worker was running then, check it. Build one by hand: digest --once"
        )
    return (
        f"digest schedule: OVERDUE - no digest for the period ending {expected.isoformat(timespec='minutes')} "
        f"({when}; last period ended {_age(now - last_end)} ago). Is sounding-worker running? Build it by hand: digest --once"
    )


def _delivery_detail(d) -> str:
    """``digest=.. attempts=.. at=.. [error=..]``: the error is a fixed token, never the webhook URL or an address."""
    from sounding.deliver import gave_up

    when = d.last_attempt_at.isoformat(timespec="minutes") if d.last_attempt_at else "-"
    err = f" error={d.error}" if d.error else ""
    if gave_up(d.status, d.attempts):
        err += f" (no more automatic retries; resend: deliver --digest {d.digest_id} --channel {d.channel})"
    return f"digest={d.digest_id} attempts={d.attempts} at={when}{err}"


def format_delivery_status(session: Session, settings: Settings) -> list[str]:
    """One line per enabled channel: the last delivery status; then every delivery still failed, so a failure behind
    a later success is not hidden. Never prints the webhook URL or an address."""
    from sounding.deliver import FAILED_DELIVERIES_SHOWN, NEWEST_DELIVERY_FIRST, failed_deliveries
    from sounding.models import Delivery

    lines = []
    for channel in sorted(settings.enabled_channels):
        if channel in ("web", "atom"):
            lines.append(f"delivery {channel}: in the database (nothing to send)")
            continue
        d = session.scalar(select(Delivery).where(Delivery.channel == channel).order_by(*NEWEST_DELIVERY_FIRST).limit(1))
        if d is None:
            lines.append(f"delivery {channel}: (never)")
            continue
        lines.append(f"delivery {channel}: {d.status} {_delivery_detail(d)}")
    failed = failed_deliveries(session)
    if not failed:
        lines.append("failed deliveries: (none)")
    else:
        lines.append(f"failed deliveries (newest first, up to {FAILED_DELIVERIES_SHOWN}):")
        lines += [f"  {d.channel} {_delivery_detail(d)}" for d in failed]
    return lines


def cmd_status(_args: argparse.Namespace) -> int:
    from sounding.db import session_scope

    print(f"version {app_version()}")
    with session_scope() as session:
        print(format_status(session))
    return 0


def format_sources(session: Session) -> str:
    sources = session.scalars(select(Source).order_by(Source.kind, Source.key)).all()
    if not sources:
        return "(no sources; add some to the profile)"
    lines = []
    for s in sources:
        fetched = s.last_fetched_at.isoformat() if s.last_fetched_at else "never"
        error = f" error={s.last_error}" if s.last_error else ""
        lines.append(
            f"{s.kind} {s.key} enabled={'yes' if s.enabled else 'no'} last_fetched={fetched} "
            f"status={s.last_status or '-'} consecutive_failures={s.consecutive_failures or 0}{error}"
        )
    return "\n".join(lines)


def cmd_sources(_args: argparse.Namespace) -> int:
    from sounding.db import session_scope

    with session_scope() as session:
        print(format_sources(session))
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    from sounding.config import get_settings
    from sounding.db import get_session_factory
    from sounding.jobs import run_fetch
    from sounding.profile import ProfileError

    if not args.once:
        print("only --once is supported here; the scheduled fetch is run by the worker", file=sys.stderr)
        return 2
    try:
        outcomes = run_fetch(get_session_factory(), get_settings(), only_source=args.source)
    except ProfileError as exc:
        print(f"profile error: {exc}", file=sys.stderr)
        return 1
    if not outcomes:
        print("nothing to fetch (no matching enabled source with an adapter)")
    for o in outcomes:
        detail = f" error={o.error}" if o.error else ""
        print(f"{o.kind} {o.key}: {o.status} {o.counts}{detail}")
    return 1 if any(o.status == "failed" for o in outcomes) else 0


def cmd_retention(args: argparse.Namespace) -> int:
    from sounding.config import get_settings
    from sounding.db import get_session_factory
    from sounding.jobs import run_retention

    if not args.once:
        print("only --once is supported here; the scheduled retention is run by the worker", file=sys.stderr)
        return 2
    counts = run_retention(get_session_factory(), get_settings())
    print(f"retention: {counts}")
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    from sounding.config import get_settings
    from sounding.db import get_session_factory
    from sounding.jobs import run_summarize
    from sounding.profile import ProfileError

    if not args.once:
        print("only --once is supported here; the scheduled summarize is run by the worker", file=sys.stderr)
        return 2
    try:
        report = run_summarize(get_session_factory(), get_settings(), only_conversation=args.conversation)
    except ProfileError as exc:
        print(f"profile error: {exc}", file=sys.stderr)
        return 1
    if report.status == "skipped":
        print("summarize skipped: LLM_PROVIDER is none (nothing was sent)")
        return 0
    for o in report.outcomes:
        extra = f" {o.code}" if o.code else (f" v{o.version}" if o.version else "")
        print(f"conversation {o.conversation_id}: {o.status}{extra}")
    for cid in report.budget_skipped_ids:
        print(f"conversation {cid}: not summarized (daily budget exceeded)")
    c = report.counts
    print(
        f"summarize: {report.status}{' (' + report.reason + ')' if report.reason else ''} selected={c['selected']} "
        f"created={c['created']} updated={c['updated']} rebuilt={c['rebuilt']} no_new={c['no_new']} "
        f"failed={c['failed']} budget_skipped={c['budget_skipped']} llm_calls={c['llm_calls']} cost=${c['cost_usd']}"
    )
    return 1 if report.reason == "config_error" else 0


def cmd_show(args: argparse.Namespace) -> int:
    from sounding.config import get_settings
    from sounding.db import session_scope
    from sounding.models import ConversationState
    from sounding.profile import ProfileError, load_profile
    from sounding.state import render_state

    language = args.language
    if not language:
        try:
            language = load_profile(get_settings().profile_path).profile.language or "en"
        except ProfileError:
            language = "en"
    with session_scope() as session:
        row = session.scalar(
            select(ConversationState)
            .where(ConversationState.conversation_id == args.conversation_id, ConversationState.language == language)
            .order_by(ConversationState.version.desc())
            .limit(1)
        )
        if row is None:
            print(f"no state for conversation {args.conversation_id} in language {language} (run: summarize --once)")
            return 0
        print(render_state(row))
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    from sounding.config import get_settings
    from sounding.db import get_session_factory
    from sounding.digest import render_digest_text
    from sounding.jobs import run_digest
    from sounding.profile import ProfileError

    if not args.once:
        print("only --once is supported here; the scheduled digest is run by the worker", file=sys.stderr)
        return 2
    try:
        report = run_digest(get_session_factory(), get_settings(), deliver=not args.no_deliver)
    except ProfileError as exc:
        print(f"profile error: {exc}", file=sys.stderr)
        return 1
    if report.status != "ok":
        print(f"digest failed: {report.reason}", file=sys.stderr)
        return 1
    print(f"digest {report.digest_id} ({'rebuilt' if report.rebuilt else 'created'}) counts={report.counts}")
    if report.delivery:
        print(f"delivery: {report.delivery}")
    print()
    print(render_digest_text(report.body, report.language))
    return 0


def cmd_deliver(args: argparse.Namespace) -> int:
    """Resend one digest by hand. Ignores the attempts limit of the automatic retry; skips ``sent`` channels unless --force."""
    from sounding.config import get_settings
    from sounding.db import get_session_factory, session_scope
    from sounding.deliver import SEND_CHANNELS, deliver_digest
    from sounding.models import Digest

    settings = get_settings()
    with session_scope() as session:
        if session.get(Digest, args.digest) is None:
            print(f"no such digest: {args.digest}", file=sys.stderr)
            return 1
    wanted = {args.channel} if args.channel else set(SEND_CHANNELS)
    if args.channel and args.channel not in settings.enabled_channels:
        print(f"channel {args.channel} is not enabled in DELIVERY_CHANNELS", file=sys.stderr)
        return 1
    summary = deliver_digest(get_session_factory(), settings, args.digest, channels=wanted, force=args.force, honor_limit=False)
    print(f"delivery: {summary}")
    return 1 if any(bad in summary for bad in ("failed(", "digest_not_found", "in_progress")) else 0


def cmd_show_digest(args: argparse.Namespace) -> int:
    from sounding.db import session_scope
    from sounding.digest import render_digest_text
    from sounding.models import Digest

    with session_scope() as session:
        q = select(Digest)
        q = q.where(Digest.id == args.digest_id) if args.digest_id is not None else q.order_by(Digest.period_end.desc(), Digest.id.desc()).limit(1)
        d = session.scalar(q)
        if d is None:
            print("no such digest (run: digest --once)" if args.digest_id is not None else "no digest yet (run: digest --once)")
            return 0
        print(f"digest {d.id} language={d.language} created_at={d.created_at.isoformat(timespec='seconds')}")
        print()
        print(render_digest_text(d.body_json, d.language))
        if args.check:
            from sounding.digestcheck import check_digest, format_problems

            problems = check_digest(d.body_json)
            print()
            print(format_problems(problems))
            return 1 if problems else 0
    return 0


def cmd_hash_password(args: argparse.Namespace) -> int:
    """Print the ``WEB_PASSWORD_HASH`` value for a password. Nothing but the hash goes to stdout; the password is never logged."""
    import getpass

    from sounding.web.auth import hash_password

    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Password: ")
        if getpass.getpass("Repeat password: ") != password:
            print("the two passwords differ", file=sys.stderr)
            return 1
    if not password:
        print("the password is empty", file=sys.stderr)
        return 1
    print(hash_password(password))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sounding")
    parser.add_argument("--version", action="version", version=f"Sounding {app_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="alembic upgrade head").set_defaults(func=cmd_migrate)
    sub.add_parser("status", help="recent job_runs and per-source counts").set_defaults(func=cmd_status)
    sub.add_parser("sources", help="sources and their state").set_defaults(func=cmd_sources)
    fetch = sub.add_parser("fetch", help="fetch sources")
    fetch.add_argument("--once", action="store_true", help="fetch once and exit")
    fetch.add_argument("--source", metavar="KEY", help="only this source (list name or feed URL)")
    fetch.set_defaults(func=cmd_fetch)
    retention = sub.add_parser("retention", help="clear old item bodies (CONTENT_RETENTION_DAYS)")
    retention.add_argument("--once", action="store_true", help="run once and exit")
    retention.set_defaults(func=cmd_retention)
    summarize = sub.add_parser("summarize", help="generate 'where it stands' for conversations with new messages")
    summarize.add_argument("--once", action="store_true", help="run once and exit")
    summarize.add_argument("--conversation", type=int, metavar="ID", help="only this conversation id")
    summarize.set_defaults(func=cmd_summarize)
    show = sub.add_parser("show", help="print the latest stored state of a conversation")
    show.add_argument("conversation_id", type=int)
    show.add_argument("--language", metavar="xx", help="state language (default: profile.language)")
    show.set_defaults(func=cmd_show)
    digest = sub.add_parser("digest", help="build the digest of the current period (rebuilds it in place if it exists)")
    digest.add_argument("--once", action="store_true", help="run once and exit")
    digest.add_argument("--no-deliver", action="store_true", help="build only; do not send")
    digest.set_defaults(func=cmd_digest)
    deliver = sub.add_parser("deliver", help="send one stored digest again (email / webhook) by hand")
    deliver.add_argument("--digest", type=int, required=True, metavar="ID")
    deliver.add_argument("--channel", choices=["email", "webhook"], help="only this channel (default: every enabled one)")
    deliver.add_argument("--force", action="store_true", help="also resend a channel that was already sent")
    deliver.set_defaults(func=cmd_deliver)
    show_digest = sub.add_parser("show-digest", help="print a stored digest (default: the latest)")
    show_digest.add_argument("digest_id", nargs="?", type=int, metavar="ID")
    show_digest.add_argument("--check", action="store_true",
                             help="also check its quality (missing source links, empty summaries, duplicates); exit 1 if any")
    show_digest.set_defaults(func=cmd_show_digest)
    hp = sub.add_parser("hash-password", help="print the WEB_PASSWORD_HASH value for a password (asks twice)")
    hp.add_argument("--stdin", action="store_true", help="read the password as one line from stdin (for scripts)")
    hp.set_defaults(func=cmd_hash_password)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
