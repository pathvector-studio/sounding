from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from sounding.db import get_engine
from sounding.models import Base

TABLES = {"sources", "items", "conversations", "events", "job_runs", "llm_calls", "conversation_states", "item_summaries", "digests", "selections", "deliveries"}


def test_upgrade_on_empty_database(infra):
    from conftest import _reset_schema_and_migrate

    _reset_schema_and_migrate()  # drops the schema, then runs `alembic upgrade head`
    with get_engine().connect() as conn:
        assert TABLES <= set(inspect(conn).get_table_names())
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0004"


def test_migration_matches_models(infra):
    with get_engine().connect() as conn:
        mc = MigrationContext.configure(conn, opts={"compare_type": True, "compare_server_default": True})
        diff = compare_metadata(mc, Base.metadata)
    assert diff == [], diff


BROKEN_STEP = '''
from alembic import op

revision = "{rev}"
down_revision = "{down}"
branch_labels = None
depends_on = None


def upgrade() -> None:
{body}


def downgrade() -> None:
    pass
'''


def test_failed_upgrade_leaves_the_database_as_before(infra, session, tmp_path):
    """An update that skips versions runs several migrations in one go. If a later one fails, the earlier ones of the
    same run (a new table, changed rows) must be rolled back too, so the previous version starts on the same database
    (docs/operations.md 5 章 6; the install.sh path is scripts/drill-restore-upgrade.sh failed-upgrade)."""
    import shutil

    import pytest
    from alembic import command
    from alembic.script import ScriptDirectory

    from sounding.cli import BACKEND_DIR, alembic_config
    from sounding.models import Source

    session.add(Source(kind="rss", key="https://feed.example.com/a.xml", url="https://feed.example.com/a.xml", last_status="ok"))
    session.commit()
    with get_engine().connect() as conn:
        head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        before = conn.execute(text("SELECT row_to_json(s)::text FROM sources s")).scalars().all()

    scripts = tmp_path / "alembic"
    shutil.copytree(BACKEND_DIR / "alembic", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    (scripts / "versions" / "9001_drill_ok.py").write_text(BROKEN_STEP.format(rev="9001", down=head, body=(
        '    op.execute("CREATE TABLE drill_partial (id int)")\n'
        '    op.execute("UPDATE sources SET last_status = \'changed by 9001\'")')))
    (scripts / "versions" / "9002_drill_fail.py").write_text(BROKEN_STEP.format(rev="9002", down="9001", body=(
        '    op.execute("SELECT 1 / 0")')))
    cfg = alembic_config()
    cfg.set_main_option("script_location", str(scripts))
    assert ScriptDirectory.from_config(cfg).get_current_head() == "9002"

    with pytest.raises(Exception, match="division by zero"):
        command.upgrade(cfg, "head")

    with get_engine().connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == head
        assert "drill_partial" not in inspect(conn).get_table_names()
        assert conn.execute(text("SELECT row_to_json(s)::text FROM sources s")).scalars().all() == before
    command.upgrade(alembic_config(), "head")  # the installed version still starts: nothing to do, still at head
    with get_engine().connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == head


def test_no_user_columns():
    for table in Base.metadata.tables.values():
        assert not [c.name for c in table.columns if "user" in c.name], table.name
