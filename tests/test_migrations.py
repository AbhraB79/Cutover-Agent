"""Alembic: fresh databases reach head; Phase 3 databases upgrade in place with data kept;
models and migrations stay in sync."""

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from cutover.db import Base, init_db, make_engine

HEAD = "0012_admin_config"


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


CYCLE_TABLES = ("messages", "notifications", "interpretations", "followups", "chat_posts", "mock_chats",
                "mock_chat_messages", "dashboard_digests")
_T = "2026-12-01 00:00:00"
# One valid row per cycle-scoped table, as a Phase 3b (0007) database holds them.
_ROWS_0007 = (
    "INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, updated_utc, "
    "followup_episode) VALUES ('A', 'x', 0, 0, 0, 'Ready - Notified', :t, :t, 0)",
    "INSERT INTO messages (direction, provider, message_id, from_addr, subject, body, auto_submitted, dry_run, "
    "fetched, real_utc, sim_utc) VALUES ('in', 'mock', '<m1@mock>', 'a@x.com', 's', 'b', 0, 0, 1, :t, :t)",
    "INSERT INTO notifications (task_id, kind, recipient, sequence, state, created_utc, updated_utc) "
    "VALUES ('A', 'ready', 'a@x.com', 1, 'sent', :t, :t)",
    "INSERT INTO interpretations (message_id, sender, decision, real_utc, sim_utc) "
    "VALUES ('<m1@mock>', 'a@x.com', 'completed', :t, :t)",
    "INSERT INTO followups (task_id, episode, step, number, due_sim_utc, fired_sim_utc, outcome, real_utc) "
    "VALUES ('A', 0, 'reminder', 1, :t, :t, 'sent', :t)",
    "INSERT INTO chat_posts (task_id, episode, kind, members_json, state, sim_utc, created_utc, updated_utc) "
    "VALUES ('A', 0, 'overdue_chat', '[]', 'sent', :t, :t, :t)",
    "INSERT INTO mock_chats (chat_id, topic, members_json, external_key, real_utc, sim_utc) "
    "VALUES ('c1', 'topic', '[]', 'overdue_chat:A:0', :t, :t)",
    "INSERT INTO mock_chat_messages (message_id, chat_id, body, real_utc, sim_utc) VALUES ('cm1', 'c1', 'b', :t, :t)",
    "INSERT INTO dashboard_digests (slot_key, trigger, subject, body, recipients_json, sim_utc, real_utc) "
    "VALUES ('slot:2026-12-01T00:00', 'scheduled', 's', 'b', '[]', :t, :t)",
)


def _db_at_0007(path) -> sa.Engine:
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{path}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0007_phase3b_mailbox")
        c.execute(text("INSERT INTO events (real_utc, sim_utc, actor, event_type) "
                       "VALUES ('2026-11-30 08:00:00', :t, 'agent', 'x')"), {"t": _T})
        for sql in _ROWS_0007:
            c.execute(text(sql), {"t": _T})
    return engine


def test_0007_db_upgrades_into_cycle_1(tmp_path):
    """Phase 11: every existing row joins cycle 1, which is current and starts at the first event."""
    engine = _db_at_0007(tmp_path / "p3b.db")
    init_db(engine)
    assert version(engine) == HEAD
    with engine.connect() as c:
        for t in CYCLE_TABLES:
            assert c.execute(text(f"SELECT cycle_id FROM {t}")).scalars().all() == [1], t
        cycles = c.execute(text("SELECT id, state, started_real_utc, first_event_id FROM test_cycles")).all()
        assert [(i, st, str(start)[:19], first) for i, st, start, first in cycles] == \
               [(1, "current", "2026-11-30 08:00:00", None)]
        assert c.execute(text("SELECT state FROM notifications")).scalar_one() == "sent"  # data kept
        assert c.execute(text("SELECT count(*) FROM control_requests")).scalar_one() == 0
    engine.dispose()


def test_0008_unique_keys_are_per_cycle(tmp_path):
    """The same idempotency key may exist once per cycle, never twice in one cycle (golden rule 5)."""
    engine = _db_at_0007(tmp_path / "keys.db")
    init_db(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO test_cycles (id, state, started_real_utc, started_by) "
                       "VALUES (2, 'current', :t, 'test')"), {"t": _T})
    same_key = {
        "notifications": "INSERT INTO notifications (cycle_id, task_id, kind, recipient, sequence, state, "
                         "created_utc, updated_utc) VALUES (:c, 'A', 'ready', 'a@x.com', 1, 'sent', :t, :t)",
        "followups": "INSERT INTO followups (cycle_id, task_id, episode, step, number, due_sim_utc, "
                     "fired_sim_utc, outcome, real_utc) VALUES (:c, 'A', 0, 'reminder', 1, :t, :t, 'sent', :t)",
        "chat_posts": "INSERT INTO chat_posts (cycle_id, task_id, episode, kind, members_json, state, sim_utc, "
                      "created_utc, updated_utc) VALUES (:c, 'A', 0, 'overdue_chat', '[]', 'sent', :t, :t, :t)",
        "dashboard_digests": "INSERT INTO dashboard_digests (cycle_id, slot_key, trigger, subject, body, "
                             "recipients_json, sim_utc, real_utc) "
                             "VALUES (:c, 'slot:2026-12-01T00:00', 'scheduled', 's', 'b', '[]', :t, :t)",
    }
    for table, sql in same_key.items():
        with engine.begin() as c:  # cycle 2: allowed
            c.execute(text(sql), {"c": 2, "t": _T})
        with pytest.raises(IntegrityError), engine.begin() as c:  # cycle 1 again: rejected
            c.execute(text(sql), {"c": 1, "t": _T})
    with pytest.raises(IntegrityError), engine.begin() as c:  # Message-ID stays globally unique
        c.execute(text("INSERT INTO messages (cycle_id, direction, provider, message_id, from_addr, subject, body, "
                       "auto_submitted, dry_run, fetched, real_utc, sim_utc) "
                       "VALUES (2, 'in', 'mock', '<m1@mock>', 'a@x.com', 's', 'b', 0, 0, 1, :t, :t)"), {"t": _T})
    with pytest.raises(IntegrityError), engine.begin() as c:  # raw SQL without a cycle fails loudly
        c.execute(text("INSERT INTO notifications (task_id, kind, recipient, sequence, state, created_utc, "
                       "updated_utc) VALUES ('A', 'ready', 'b@x.com', 1, 'sent', :t, :t)"), {"t": _T})
    engine.dispose()


def test_0008_downgrades_with_one_cycle(tmp_path):
    """Downgrade (documented: works while only one cycle exists) restores the 0007 keys and keeps data."""
    from alembic import command

    from cutover.migrate import alembic_config

    engine = _db_at_0007(tmp_path / "down.db")
    init_db(engine)
    with engine.begin() as c:
        command.downgrade(alembic_config(c), "0007_phase3b_mailbox")
    insp = inspect(engine)
    assert "test_cycles" not in insp.get_table_names()
    assert {uc["name"]: uc["column_names"] for uc in insp.get_unique_constraints("notifications")} == \
           {"uq_notification_key": ["task_id", "kind", "recipient", "sequence"]}
    assert [uc["column_names"] for uc in insp.get_unique_constraints("dashboard_digests")] == [["slot_key"]]
    with engine.connect() as c:
        assert c.execute(text("SELECT state FROM notifications")).scalar_one() == "sent"
    engine.dispose()


def test_0009_summary_columns_upgrade_and_downgrade(tmp_path):
    """Existing tasks get no parent and Manual; the downgrade drops the columns in place (FKs kept)."""
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 's.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0008_test_cycles")
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, "
                       "followup_episode, created_utc, updated_utc) VALUES "
                       "('T1', 'x', 0, 0, 0, 'Completed', 0, '2026-01-01', '2026-01-01')"))
        c.execute(text("INSERT INTO task_deps (task_id, depends_on) VALUES ('T1', 'T1')"))
    init_db(engine)
    with engine.connect() as c:
        row = c.execute(text("SELECT parent_id, completion_mode, auto_completed_sim_utc FROM tasks")).one()
    assert tuple(row) == (None, "Manual", None)
    with engine.begin() as c:
        command.downgrade(alembic_config(c), "0008_test_cycles")
    cols = {col["name"] for col in inspect(engine).get_columns("tasks")}
    assert not cols & {"parent_id", "completion_mode", "auto_completed_sim_utc"}
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM task_deps")).scalar_one() == 1
    engine.dispose()


def test_0010_teams_replies_upgrade_and_downgrade(tmp_path):
    """Existing interpretations become 'email'; agent posts get no sender; the downgrade drops in place."""
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 't.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0009_summary_tasks")
        c.execute(text("INSERT INTO interpretations (message_id, sender, decision, real_utc, sim_utc, cycle_id) "
                       "VALUES ('<m@x>', 'a@x.com', 'COMPLETE', '2026-01-01', '2026-01-01', 1)"))
        c.execute(text("INSERT INTO mock_chats (chat_id, topic, members_json, external_key, real_utc, sim_utc, "
                       "cycle_id) VALUES ('c1', 't', '[]', 'k1', '2026-01-01', '2026-01-01', 1)"))
        c.execute(text("INSERT INTO mock_chat_messages (message_id, chat_id, body, real_utc, sim_utc, cycle_id) "
                       "VALUES ('m1', 'c1', 'b', '2026-01-01', '2026-01-01', 1)"))
    init_db(engine)
    with engine.connect() as c:
        assert c.execute(text("SELECT channel FROM interpretations")).scalar_one() == "email"
        assert tuple(c.execute(text("SELECT sender_email, fetched FROM mock_chat_messages")).one()) == (None, 0)
    assert "chat_replies" in inspect(engine).get_table_names()
    with engine.begin() as c:
        command.downgrade(alembic_config(c), "0009_summary_tasks")
    insp = inspect(engine)
    assert "chat_replies" not in insp.get_table_names()
    assert "channel" not in {col["name"] for col in insp.get_columns("interpretations")}
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM mock_chat_messages")).scalar_one() == 1
    engine.dispose()


def test_0011_review_category_upgrade_and_downgrade(tmp_path):
    """Phase 18: existing tasks become review_status 'No' with no category; the downgrade drops both in place
    and keeps the task."""
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 't.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0010_teams_replies")
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                       "updated_utc) VALUES ('A', 'x', 0, 0, 0, 'Completed', :t, :t)"), {"t": "2026-12-01 00:00:00"})
    init_db(engine)
    assert version(engine) == HEAD
    with engine.connect() as c:
        assert tuple(c.execute(text("SELECT review_status, category, status FROM tasks")).one()) == \
            ("No", None, "Completed")
    with engine.begin() as c:
        command.downgrade(alembic_config(c), "0010_teams_replies")
    cols = {col["name"] for col in inspect(engine).get_columns("tasks")}
    assert "review_status" not in cols and "category" not in cols
    with engine.connect() as c:
        assert c.execute(text("SELECT status FROM tasks WHERE task_id = 'A'")).scalar_one() == "Completed"
    engine.dispose()


def test_0012_admin_config_is_additive_upgrade_and_downgrade(tmp_path):
    """v0.23: four new, empty tables; existing data untouched; the downgrade drops only them."""
    from alembic import command

    from cutover.migrate import alembic_config

    engine = make_engine(f"sqlite:///{tmp_path / 'a.db'}")
    with engine.begin() as c:
        command.upgrade(alembic_config(c), "0011_review_category")
        c.execute(text("INSERT INTO tasks (task_id, name, critical, quarantined, removed, status, created_utc, "
                       "updated_utc) VALUES ('A', 'x', 0, 0, 0, 'Completed', :t, :t)"), {"t": "2026-12-01 00:00:00"})
    before = set(inspect(engine).get_table_names())
    init_db(engine)
    assert version(engine) == "0012_admin_config"
    new = {"client_settings", "client_secrets", "allowlist_uploads", "allowlist_entries"}
    assert set(inspect(engine).get_table_names()) == before | new
    with engine.connect() as c:
        assert c.execute(text("SELECT status FROM tasks")).scalar_one() == "Completed"
        for t in new:
            assert c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() == 0
    with engine.begin() as c:
        command.downgrade(alembic_config(c), "0011_review_category")
    assert set(inspect(engine).get_table_names()) == before
    engine.dispose()
