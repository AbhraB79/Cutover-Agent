"""Alembic: fresh databases reach head; Phase 3 databases upgrade in place with data kept;
models and migrations stay in sync."""

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text

from cutover.db import Base, init_db, make_engine

HEAD = "0006_pg_append_only_events"


def version(engine) -> str:
    with engine.connect() as c:
        return c.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_fresh_db_reaches_head_and_matches_models(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    init_db(engine)
    init_db(engine)  # idempotent
    assert version(engine) == HEAD
    with engine.connect() as c:
        diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    assert diff == [], diff
    engine.dispose()


def test_events_stay_append_only(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'e.db'}")
    init_db(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO events (real_utc, sim_utc, actor, event_type) VALUES (:t, :t, 'x', 'y')"),
                  {"t": "2026-01-01 00:00:00"})
    with engine.begin() as c:
        try:
            c.execute(text("DELETE FROM events"))
            raise AssertionError("delete should fail")
        except sa.exc.DatabaseError as exc:
            assert "append-only" in str(exc)
    engine.dispose()


def _phase3_db(path) -> sa.Engine:
    """A database as Phase 3 left it: create_all() of the old schema, no alembic_version."""
    md = sa.MetaData()
    sa.Table("tasks", md, sa.Column("task_id", sa.String(64), primary_key=True),
             sa.Column("name", sa.Text, nullable=False), sa.Column("sheet_row", sa.Integer),
             sa.Column("row_no", sa.Integer), sa.Column("section", sa.String(255)),
             sa.Column("system", sa.String(255)), sa.Column("phase", sa.String(100)),
             sa.Column("assigned_to", sa.String(255)), sa.Column("backup", sa.String(255)),
             sa.Column("primary_email", sa.String(320)), sa.Column("backup_email", sa.String(320)),
             sa.Column("support_team_email", sa.String(320)), sa.Column("predecessors_raw", sa.Text),
             sa.Column("planned_start_utc", sa.DateTime), sa.Column("planned_end_utc", sa.DateTime),
             sa.Column("duration_min", sa.Integer), sa.Column("stream", sa.String(255)),
             sa.Column("team", sa.String(255)), sa.Column("extra_teams", sa.String(500)),
             sa.Column("plan", sa.String(255)), sa.Column("critical", sa.Boolean, nullable=False),
             sa.Column("quarantined", sa.Boolean, nullable=False, index=True),
             sa.Column("quarantine_reason", sa.Text), sa.Column("removed", sa.Boolean, nullable=False),
             sa.Column("status", sa.String(50), nullable=False, index=True),
             sa.Column("percent_complete", sa.Float), sa.Column("comments", sa.Text),
             sa.Column("created_utc", sa.DateTime, nullable=False),
             sa.Column("updated_utc", sa.DateTime, nullable=False))
    sa.Table("notifications", md, sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
             sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.task_id"), nullable=False, index=True),
             sa.Column("kind", sa.String(30), nullable=False), sa.Column("recipient", sa.String(320), nullable=False),
             sa.Column("sequence", sa.Integer, nullable=False), sa.Column("state", sa.String(20), nullable=False,
                                                                          index=True),
             sa.Column("reason", sa.Text), sa.Column("provider", sa.String(20)),
             sa.Column("message_id", sa.String(255)),
             sa.Column("created_utc", sa.DateTime, nullable=False),
             sa.Column("updated_utc", sa.DateTime, nullable=False),
             sa.UniqueConstraint("task_id", "kind", "recipient", "sequence", name="uq_notification_key"))
    engine = make_engine(f"sqlite:///{path}")
    md.create_all(engine)
    t = "2026-12-01 00:00:00"
    with engine.begin() as c:
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                       "updated_utc) VALUES ('A', 'Open client', 0, 0, 0, 'Ready - Notified', :t, :t)"), {"t": t})
        c.execute(text("INSERT INTO notifications (task_id, kind, recipient, sequence, state, created_utc, "
                       "updated_utc) VALUES ('A', 'ready', 'a@x.com', 1, 'sent', :t, :t)"), {"t": t})
    return engine


def test_phase3_db_upgrades_in_place_keeping_data(tmp_path):
    engine = _phase3_db(tmp_path / "old.db")
    init_db(engine)
    assert version(engine) == HEAD
    insp = inspect(engine)
    assert "interpretations" in insp.get_table_names()
    assert "actual_end_utc" in {c["name"] for c in insp.get_columns("tasks")}
    cols = {c["name"]: c for c in insp.get_columns("notifications")}
    assert cols["task_id"]["nullable"] and "inbound_message_id" in cols
    with engine.connect() as c:
        assert c.execute(text("SELECT status FROM tasks")).scalar_one() == "Ready - Notified"
        assert c.execute(text("SELECT state FROM notifications")).scalar_one() == "sent"
    assert {uc["name"] for uc in insp.get_unique_constraints("notifications")} == {"uq_notification_key"}
    engine.dispose()


def test_0002_db_upgrades_and_backfills_notified_time(tmp_path):
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 'p4.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0002_phase4_replies")
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                       "updated_utc) VALUES ('A', 'x', 0, 0, 0, 'Ready - Notified', :t, :t)"),
                  {"t": "2026-12-01 00:00:00"})
        for sim, kind in (("2026-12-05 03:00:00", "ready"), ("2026-12-05 05:00:00", "escalation")):
            c.execute(text("INSERT INTO events (real_utc, sim_utc, actor, event_type, entity_id, after_json) "
                           "VALUES (:t, :sim, 'agent', 'notification_sent', 'A', :after)"),
                      {"t": "2026-12-01 00:00:00", "sim": sim,
                       "after": f'{{"recipient": "a@x.com", "kind": "{kind}", "message_id": "m"}}'})
    init_db(engine)
    assert version(engine) == HEAD
    with engine.connect() as c:
        row = c.execute(text("SELECT ready_notified_sim_utc, followup_episode FROM tasks")).one()
    assert str(row[0]).startswith("2026-12-05 03:00:00") and row[1] == 0
    assert "followups" in inspect(engine).get_table_names()
    engine.dispose()


def test_0003_db_upgrades_and_backfills_actual_start(tmp_path):
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 'p5.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0003_followups")
        for tid in ("A", "B"):
            c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                           "updated_utc, followup_episode) VALUES (:id, 'x', 0, 0, 0, 'In Progress', :t, :t, 0)"),
                      {"id": tid, "t": "2026-12-01 00:00:00"})
        for sim, etype, status in (("2026-12-05 03:00:00", "task_status_changed", "In Progress"),
                                   ("2026-12-05 04:00:00", "task_status_override", "Blocked"),
                                   ("2026-12-05 05:00:00", "task_status_override", "In Progress")):
            c.execute(text("INSERT INTO events (real_utc, sim_utc, actor, event_type, entity_id, after_json) "
                           "VALUES (:t, :sim, 'agent', :et, 'A', :after)"),
                      {"t": "2026-12-01 00:00:00", "sim": sim, "et": etype, "after": f'{{"status": "{status}"}}'})
        c.execute(text("INSERT INTO followups (task_id, episode, step, number, due_sim_utc, fired_sim_utc, "
                       "recipient, outcome, real_utc) VALUES ('A', 0, 'reminder', 1, :t, :t, 'a@x.com', 'sent', :t)"),
                  {"t": "2026-12-01 00:00:00"})
    init_db(engine)
    assert version(engine) == HEAD
    with engine.connect() as c:
        starts = dict(c.execute(text("SELECT task_id, actual_start_utc FROM tasks")).all())
        kept = c.execute(text("SELECT recipient FROM followups")).scalar_one()
    assert str(starts["A"]).startswith("2026-12-05 03:00:00") and starts["B"] is None
    assert kept == "a@x.com"
    assert "stream" in {col["name"] for col in inspect(engine).get_columns("people")}
    engine.dispose()


def test_0004_db_upgrades_keeping_data(tmp_path):
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 'p7.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0004_phase7_forecast")
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                       "updated_utc, followup_episode) VALUES ('A', 'x', 0, 0, 0, 'In Progress', :t, :t, 2)"),
                  {"t": "2026-12-01 00:00:00"})
    init_db(engine)
    assert version(engine) == HEAD
    with engine.connect() as c:
        assert c.execute(text("SELECT followup_episode FROM tasks WHERE task_id = 'A'")).scalar_one() == 2
    names = set(inspect(engine).get_table_names())
    assert {"chat_posts", "mock_chats", "mock_chat_messages", "dashboard_digests"} <= names
    engine.dispose()
