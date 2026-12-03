"""Phase 7 forecast + hierarchical escalation (FR-11): tasks.actual_start_utc,
people.stream (Workstream Lead's stream), followups.recipient widened to Text
(a Workstream Lead / Leadership step may go to several people).

Revision ID: 0004_phase7_forecast
Revises: 0003_followups
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_phase7_forecast"
down_revision = "0003_followups"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as b:
        b.add_column(sa.Column("actual_start_utc", sa.DateTime, nullable=True))

    # Tasks already moved to In Progress before this migration: first time they did (audit trail).
    op.execute(
        "UPDATE tasks SET actual_start_utc = ("
        " SELECT MIN(e.sim_utc) FROM events e"
        " WHERE e.event_type IN ('task_status_changed', 'task_status_override')"
        "   AND e.entity_id = tasks.task_id"
        "   AND e.after_json LIKE '%\"status\": \"In Progress\"%')"
        " WHERE actual_start_utc IS NULL"
    )

    with op.batch_alter_table("people") as b:
        b.add_column(sa.Column("stream", sa.String(255), nullable=True))

    with op.batch_alter_table("followups") as b:
        b.alter_column("recipient", existing_type=sa.String(320), type_=sa.Text)


def downgrade() -> None:
    with op.batch_alter_table("followups") as b:
        b.alter_column("recipient", existing_type=sa.Text, type_=sa.String(320))
    with op.batch_alter_table("people") as b:
        b.drop_column("stream")
    with op.batch_alter_table("tasks") as b:
        b.drop_column("actual_start_utc")
