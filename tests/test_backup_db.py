"""Phase 9: online SQLite backup, retention, restore guard and round trip."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from cutover.agent.lease import acquire, release
from cutover.db import Task, init_db, make_engine, utcnow_naive
from cutover.tools.backup_db import backup, db_path_from_url, restore


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cutover.db"
    engine = make_engine(f"sqlite:///{path}")
    init_db(engine)
    with Session(engine) as s, s.begin():
        s.add(Task(task_id="A", name="before", created_utc=utcnow_naive(), updated_utc=utcnow_naive()))
    yield engine, path
    engine.dispose()


def test_backup_while_open_keeps_n_and_restores(db, tmp_path):
    engine, path = db
    t0 = datetime(2026, 12, 5, tzinfo=UTC)
    files = [backup(path, tmp_path / "b", keep=2, now=t0 + timedelta(hours=h)) for h in range(3)]
    assert sorted(p.name for p in (tmp_path / "b").glob("*.db")) == [files[1].name, files[2].name]
    with Session(engine) as s, s.begin():
        s.get(Task, "A").name = "after"
    restore(files[-1], path)
    engine.dispose()
    with Session(engine) as s:
        assert s.get(Task, "A").name == "before"


def test_restore_refuses_while_an_agent_holds_the_lease(db, tmp_path):
    engine, path = db
    f = backup(path, tmp_path / "b", keep=5)
    acquire(engine, "agent-1", 90)
    with pytest.raises(SystemExit, match="an agent is running"):
        restore(f, path)
    release(engine, "agent-1")
    restore(f, path)


def test_invalid_inputs(tmp_path):
    with pytest.raises(SystemExit, match="SQLite"):
        db_path_from_url("postgresql://u@h/db")
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database")
    with pytest.raises(SystemExit):
        restore(bad, tmp_path / "x.db")
