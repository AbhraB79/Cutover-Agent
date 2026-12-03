"""Phase 9: offline PostgreSQL compatibility check (no server, no driver).

What it proves: every table/index DDL and every SQL statement the engine issues in a
realistic run compiles with the PostgreSQL dialect, and the migrations after 0002 render
to valid-looking PostgreSQL DDL incl. the append-only audit triggers. What it does NOT
prove: runtime behaviour on a real server (see docs/AZURE_READINESS.md).
"""

import io
import re
from pathlib import Path

from alembic import command
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from cutover.db import Base
from cutover.migrate import alembic_config

PG = postgresql.dialect()
SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"


def test_every_model_table_and_index_compiles_for_postgresql():
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=PG))
        assert "CREATE TABLE" in ddl
        for idx in table.indexes:
            str(CreateIndex(idx).compile(dialect=PG))


def test_migrations_render_postgresql_sql_with_audit_triggers():
    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", "postgresql://offline/check")
    buf = io.StringIO()
    cfg.output_buffer = buf
    # 0001 inspects the live database and 0002 rebuilds a table via reflection: both need a
    # connection, so the offline render starts after them (they are plain CREATE/ALTER otherwise).
    command.upgrade(cfg, "0002_phase4_replies:head", sql=True)
    sql = buf.getvalue()
    assert "ALTER TABLE followups ALTER COLUMN recipient TYPE TEXT" in sql
    assert "CREATE TABLE chat_posts" in sql and "CREATE TABLE dashboard_digests" in sql
    assert "CREATE OR REPLACE FUNCTION events_append_only()" in sql
    assert "BEFORE UPDATE OR DELETE ON events" in sql and "BEFORE TRUNCATE ON events" in sql
    assert "PRAGMA" not in sql and "AUTOINCREMENT" not in sql


def test_no_sqlite_only_sql_outside_dialect_guards():
    sqlite_only = re.compile(r"\b(julianday|datetime\(|strftime\(|INSERT OR|ifnull|GLOB)\b", re.IGNORECASE)
    hits = []
    for path in SRC.rglob("*.py"):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if 'text("' in line or "op.execute(" in line or "exec_driver_sql" in line:
                if sqlite_only.search(line):
                    hits.append(f"{path.relative_to(SRC)}:{no}")
    assert hits == []


def test_engine_statements_of_a_realistic_run_compile_for_postgresql(tmp_path):
    """Capture every Core/ORM statement of a busy scenario and compile it for PostgreSQL."""
    from chat_helpers import NOW, build, settings
    from cutover.adapters.chat_mock import MockChatProvider
    from cutover.adapters.mail_mock import MockMailProvider
    from cutover.engine.access import make_principal
    from cutover.engine.dashboard_email import send_digest
    from cutover.engine.followups import process_followups
    from cutover.engine.forecast_alert import check_forecast
    from cutover.engine.overdue_chat import process_overdue_chats
    from cutover.engine.queries import snapshot, visible_chats

    engine, ro, clock, _ = build(tmp_path)
    seen = []

    def capture(conn, clauseelement, multiparams, params, execution_options):  # noqa: ANN001
        seen.append(clauseelement)

    for e in (engine, ro):
        event.listen(e, "before_execute", capture)
    s_ = settings(cutover_start="2026-12-05T08:00")
    mail = MockMailProvider(engine, clock)
    process_followups(engine, mail, s_, clock)
    process_overdue_chats(engine, MockChatProvider(engine, clock), s_, clock)
    check_forecast(engine, s_, clock)
    send_digest(engine, mail, s_, clock)
    with Session(ro) as s:
        for role, kw in (("Leadership", {}), ("Assignee", {"email": "tester1@example.com"}),
                         ("Workstream Lead", {"stream": "Finance"})):
            p = make_principal(s, role, **kw)
            snapshot(s, p, NOW, s_)
            visible_chats(s, p, NOW.tzinfo)
    compiled = 0
    for stmt in seen:
        if hasattr(stmt, "compile") and not isinstance(stmt, str):
            stmt.compile(dialect=PG)
            compiled += 1
    assert compiled > 50
    engine.dispose()
    ro.dispose()
