"""Baseline: the schema as of Phase 3 (created by create_all() before Alembic).

Idempotent on purpose: each table is created only if it is missing, so an existing
Phase 0-3 database is adopted without stamping, and a fresh one is built fully.
Frozen: never edit this file; add a new revision instead.

Revision ID: 0001_baseline
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events "
    "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
    "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END",
)


def _ix(table: str, *cols: str) -> None:
    for c in cols:
        op.create_index(f"ix_{table}_{c}", table, [c])


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "heartbeat" not in existing:
        op.create_table(
            "heartbeat",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("real_utc", sa.DateTime, nullable=False),
            sa.Column("simulated_utc", sa.DateTime, nullable=False),
            sa.Column("host", sa.String(255), nullable=False),
            sa.Column("pid", sa.Integer, nullable=False),
            sa.Column("loop_count", sa.Integer, nullable=False),
        )
        _ix("heartbeat", "real_utc")

    if "app_state" not in existing:
        op.create_table(
            "app_state",
            sa.Column("key", sa.String(100), primary_key=True),
            sa.Column("value", sa.String(1000), nullable=False),
            sa.Column("updated_utc", sa.DateTime, nullable=False),
        )

    if "tasks" not in existing:
        op.create_table(
            "tasks",
            sa.Column("task_id", sa.String(64), primary_key=True),
            sa.Column("name", sa.Text, nullable=False),
            sa.Column("sheet_row", sa.Integer),
            sa.Column("row_no", sa.Integer),
            sa.Column("section", sa.String(255)),
            sa.Column("system", sa.String(255)),
            sa.Column("phase", sa.String(100)),
            sa.Column("assigned_to", sa.String(255)),
            sa.Column("backup", sa.String(255)),
            sa.Column("primary_email", sa.String(320)),
            sa.Column("backup_email", sa.String(320)),
            sa.Column("support_team_email", sa.String(320)),
            sa.Column("predecessors_raw", sa.Text),
            sa.Column("planned_start_utc", sa.DateTime),
            sa.Column("planned_end_utc", sa.DateTime),
            sa.Column("duration_min", sa.Integer),
            sa.Column("stream", sa.String(255)),
            sa.Column("team", sa.String(255)),
            sa.Column("extra_teams", sa.String(500)),
            sa.Column("plan", sa.String(255)),
            sa.Column("critical", sa.Boolean, nullable=False),
            sa.Column("quarantined", sa.Boolean, nullable=False),
            sa.Column("quarantine_reason", sa.Text),
            sa.Column("removed", sa.Boolean, nullable=False),
            sa.Column("status", sa.String(50), nullable=False),
            sa.Column("percent_complete", sa.Float),
            sa.Column("comments", sa.Text),
            sa.Column("created_utc", sa.DateTime, nullable=False),
            sa.Column("updated_utc", sa.DateTime, nullable=False),
        )
        _ix("tasks", "quarantined", "status")

    if "task_deps" not in existing:
        op.create_table(
            "task_deps",
            sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.task_id"), primary_key=True),
            sa.Column("depends_on", sa.String(64), sa.ForeignKey("tasks.task_id"), primary_key=True),
        )

    if "people" not in existing:
        op.create_table(
            "people",
            sa.Column("email", sa.String(320), primary_key=True),
            sa.Column("name", sa.String(255)),
            sa.Column("manager_email", sa.String(320)),
            sa.Column("level", sa.String(50)),
            sa.Column("role", sa.String(100)),
        )

    if "support_teams" not in existing:
        op.create_table(
            "support_teams",
            sa.Column("key", sa.String(100), primary_key=True),
            sa.Column("email", sa.String(320), nullable=False),
        )

    if "plan_imports" not in existing:
        op.create_table(
            "plan_imports",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("real_utc", sa.DateTime, nullable=False),
            sa.Column("source", sa.String(500), nullable=False),
            sa.Column("actor", sa.String(100), nullable=False),
            sa.Column("ok", sa.Boolean, nullable=False),
            sa.Column("strict", sa.Boolean, nullable=False),
            sa.Column("report_json", sa.Text, nullable=False),
        )
        _ix("plan_imports", "real_utc")

    if "events" not in existing:
        op.create_table(
            "events",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("real_utc", sa.DateTime, nullable=False),
            sa.Column("sim_utc", sa.DateTime, nullable=False),
            sa.Column("actor", sa.String(100), nullable=False),
            sa.Column("event_type", sa.String(50), nullable=False),
            sa.Column("entity_type", sa.String(50)),
            sa.Column("entity_id", sa.String(100)),
            sa.Column("before_json", sa.Text),
            sa.Column("after_json", sa.Text),
            sa.Column("reason", sa.Text),
        )
        _ix("events", "real_utc", "event_type", "entity_id")

    if "messages" not in existing:
        op.create_table(
            "messages",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("direction", sa.String(3), nullable=False),
            sa.Column("provider", sa.String(20), nullable=False),
            sa.Column("message_id", sa.String(255), nullable=False, unique=True),
            sa.Column("in_reply_to", sa.String(255)),
            sa.Column("from_addr", sa.String(320), nullable=False),
            sa.Column("to_addr", sa.String(320)),
            sa.Column("subject", sa.Text, nullable=False),
            sa.Column("body", sa.Text, nullable=False),
            sa.Column("task_id", sa.String(64)),
            sa.Column("auto_submitted", sa.Boolean, nullable=False),
            sa.Column("spf", sa.String(20)),
            sa.Column("dkim", sa.String(20)),
            sa.Column("dry_run", sa.Boolean, nullable=False),
            sa.Column("fetched", sa.Boolean, nullable=False),
            sa.Column("real_utc", sa.DateTime, nullable=False),
            sa.Column("sim_utc", sa.DateTime, nullable=False),
        )
        _ix("messages", "direction", "from_addr", "to_addr", "task_id", "real_utc")

    if "notifications" not in existing:
        op.create_table(
            "notifications",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.task_id"), nullable=False),
            sa.Column("kind", sa.String(30), nullable=False),
            sa.Column("recipient", sa.String(320), nullable=False),
            sa.Column("sequence", sa.Integer, nullable=False),
            sa.Column("state", sa.String(20), nullable=False),
            sa.Column("reason", sa.Text),
            sa.Column("provider", sa.String(20)),
            sa.Column("message_id", sa.String(255)),
            sa.Column("created_utc", sa.DateTime, nullable=False),
            sa.Column("updated_utc", sa.DateTime, nullable=False),
            sa.UniqueConstraint("task_id", "kind", "recipient", "sequence", name="uq_notification_key"),
        )
        _ix("notifications", "task_id", "state")

    if op.get_bind().dialect.name == "sqlite":
        for ddl in _TRIGGERS:
            op.execute(ddl)


def downgrade() -> None:
    raise NotImplementedError("the baseline cannot be downgraded")
