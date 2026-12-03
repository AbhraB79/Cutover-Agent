"""Database access: engine setup, tables and tiny helpers.

WHY SQLite in WAL mode: the agent writes while the UI reads from another
container. WAL lets readers and one writer work at the same time without
"database is locked" errors. The same SQLAlchemy models run on PostgreSQL later.

All datetimes are stored as naive UTC (SQLite has no timezone type);
convert to TIMEZONE only for display.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    select,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class Heartbeat(Base):
    """One row per agent loop iteration: proves the agent is alive."""

    __tablename__ = "heartbeat"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    simulated_utc: Mapped[datetime] = mapped_column(DateTime)
    host: Mapped[str] = mapped_column(String(255))
    pid: Mapped[int] = mapped_column(Integer)
    loop_count: Mapped[int] = mapped_column(Integer)


class AppState(Base):
    """Small key/value store for runtime switches shared by agent and UI
    (clock offset now; pause flag later)."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(String(1000))
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class Task(Base):
    """One cutover task. Plan-owned fields are refreshed on every import; status,
    percent_complete and comments come from the plan only when the task is first
    created. After that the agent/Cutover Manager own them in the DB."""

    __tablename__ = "tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(Text, default="")
    sheet_row: Mapped[int | None] = mapped_column(Integer)
    row_no: Mapped[int | None] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(String(255))
    system: Mapped[str | None] = mapped_column(String(255))
    phase: Mapped[str | None] = mapped_column(String(100))
    assigned_to: Mapped[str | None] = mapped_column(String(255))
    backup: Mapped[str | None] = mapped_column(String(255))
    primary_email: Mapped[str | None] = mapped_column(String(320))
    backup_email: Mapped[str | None] = mapped_column(String(320))
    support_team_email: Mapped[str | None] = mapped_column(String(320))
    predecessors_raw: Mapped[str | None] = mapped_column(Text)
    planned_start_utc: Mapped[datetime | None] = mapped_column(DateTime)
    planned_end_utc: Mapped[datetime | None] = mapped_column(DateTime)
    duration_min: Mapped[int | None] = mapped_column(Integer)
    stream: Mapped[str | None] = mapped_column(String(255))
    team: Mapped[str | None] = mapped_column(String(255))
    extra_teams: Mapped[str | None] = mapped_column(String(500))  # informational, "; "-joined
    plan: Mapped[str | None] = mapped_column(String(255))
    critical: Mapped[bool] = mapped_column(Boolean, default=False)
    # quarantined tasks must never become ready (bad predecessor, cycle, duplicate ID)
    quarantined: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    quarantine_reason: Mapped[str | None] = mapped_column(Text)
    removed: Mapped[bool] = mapped_column(Boolean, default=False)  # gone from the latest plan
    # runtime (DB-owned after creation)
    status: Mapped[str] = mapped_column(String(50), default="Not Started", index=True)
    percent_complete: Mapped[float | None] = mapped_column(Float)
    comments: Mapped[str | None] = mapped_column(Text)
    created_utc: Mapped[datetime] = mapped_column(DateTime)
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class TaskDep(Base):
    """task_id cannot start before depends_on is completed."""

    __tablename__ = "task_deps"

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), primary_key=True)
    depends_on: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), primary_key=True)


class Person(Base):
    __tablename__ = "people"

    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    manager_email: Mapped[str | None] = mapped_column(String(320))
    level: Mapped[str | None] = mapped_column(String(50))
    role: Mapped[str | None] = mapped_column(String(100))


class SupportTeam(Base):
    __tablename__ = "support_teams"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    email: Mapped[str] = mapped_column(String(320))


class PlanImport(Base):
    """One row per import attempt (successful or not), with the full report as JSON."""

    __tablename__ = "plan_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    source: Mapped[str] = mapped_column(String(500))
    actor: Mapped[str] = mapped_column(String(100))
    ok: Mapped[bool] = mapped_column(Boolean)
    strict: Mapped[bool] = mapped_column(Boolean)
    report_json: Mapped[str] = mapped_column(Text)


class Event(Base):
    """Append-only audit trail (golden rule 4). Never updated or deleted:
    SQLite triggers created in init_db() reject UPDATE and DELETE."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    actor: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[str | None] = mapped_column(String(100), index=True)
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)


_APPEND_ONLY_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events "
    "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
    "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END",
)


def utcnow_naive() -> datetime:
    """Real wall-clock UTC for row bookkeeping (not engine logic: use Clock there)."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Convert an aware datetime to the naive-UTC form we store."""
    if dt.tzinfo is None:
        raise ValueError("expected a timezone-aware datetime")
    return dt.astimezone(UTC).replace(tzinfo=None)


def make_engine(url: str) -> Engine:
    """Create an engine; for SQLite enable WAL, a busy timeout and FK checks."""
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    if is_sqlite and parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, future=True)

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def init_db(engine: Engine) -> None:
    """Create missing tables. Safe to call from both containers (idempotent).
    Schema migrations (Alembic) come later when tables start changing."""
    Base.metadata.create_all(engine)
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for ddl in _APPEND_ONLY_TRIGGERS:
                conn.execute(text(ddl))


def latest_heartbeat(session: Session) -> Heartbeat | None:
    return session.scalars(select(Heartbeat).order_by(Heartbeat.id.desc()).limit(1)).first()


def get_state(session: Session, key: str, default: str | None = None) -> str | None:
    row = session.get(AppState, key)
    return row.value if row else default


def set_state(session: Session, key: str, value: str) -> None:
    """Upsert a key; caller commits."""
    row = session.get(AppState, key)
    if row is None:
        session.add(AppState(key=key, value=value, updated_utc=utcnow_naive()))
    else:
        row.value = value
        row.updated_utc = utcnow_naive()
