"""Phase 5 follow-ups (FR-05 reminders, FR-04 backup, manager escalation):
followups table, tasks.ready_notified_sim_utc, tasks.followup_episode.

Revision ID: 0003_followups
Revises: 0002_phase4_replies
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_followups"
down_revision = "0002_phase4_replies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as b:
        b.add_column(sa.Column("ready_notified_sim_utc", sa.DateTime, nullable=True))
        b.add_column(sa.Column("followup_episode", sa.Integer, nullable=False, server_default="0"))

    # Tasks notified before this migration: take the simulated time of their ready email.
    op.execute(
        "UPDATE tasks SET ready_notified_sim_utc = ("
        " SELECT MAX(e.sim_utc) FROM events e"
        " WHERE e.event_type = 'notification_sent' AND e.entity_id = tasks.task_id"
        "   AND e.after_json LIKE '%\"kind\": \"ready\"%')"
        " WHERE ready_notified_sim_utc IS NULL"
    )

    op.create_table(
        "followups",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.task_id"), nullable=False),
        sa.Column("episode", sa.Integer, nullable=False),
        sa.Column("step", sa.String(20), nullable=False),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("due_sim_utc", sa.DateTime, nullable=False),
        sa.Column("fired_sim_utc", sa.DateTime, nullable=False),
        sa.Column("recipient", sa.String(320)),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("notification_id", sa.Integer),
        sa.Column("reason", sa.Text),
        sa.Column("real_utc", sa.DateTime, nullable=False),
        sa.UniqueConstraint("task_id", "episode", "step", "number", name="uq_followup_step"),
    )
    op.create_index("ix_followups_task_id", "followups", ["task_id"])


def downgrade() -> None:
    op.drop_table("followups")
    with op.batch_alter_table("tasks") as b:
        b.drop_column("followup_episode")
        b.drop_column("ready_notified_sim_utc")
