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

from sqlalchemy import DateTime, Engine, Integer, String, create_engine, event, select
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
