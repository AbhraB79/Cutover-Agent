"""Phase 4 reply handling: interpretations table, tasks.actual_end_utc,
notifications.task_id nullable (escalations of untagged replies) and
notifications.inbound_message_id.

Revision ID: 0002_phase4_replies
Revises: 0001_baseline
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_phase4_replies"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as b:
        b.add_column(sa.Column("actual_end_utc", sa.DateTime, nullable=True))

    # SQLite cannot drop NOT NULL in place: batch mode copies the table (data kept).
    with op.batch_alter_table("notifications", recreate="always") as b:
        b.alter_column("task_id", existing_type=sa.String(64), nullable=True)
        b.add_column(sa.Column("inbound_message_id", sa.String(255), nullable=True))
        b.create_index("ix_notifications_inbound_message_id", ["inbound_message_id"])

    op.create_table(
        "interpretations",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("message_id", sa.String(255), nullable=False, unique=True),
        sa.Column("task_id", sa.String(64)),
        sa.Column("sender", sa.String(320), nullable=False),
        sa.Column("intent", sa.String(30)),
        sa.Column("confidence", sa.Float),
        sa.Column("summary", sa.Text),
        sa.Column("evidence_quote", sa.Text),
        sa.Column("issue_description", sa.Text),
        sa.Column("suggested_support_team", sa.String(255)),
        sa.Column("available_from", sa.String(255)),
        sa.Column("evidence_ok", sa.Boolean),
        sa.Column("model", sa.String(100)),
        sa.Column("input_tokens", sa.Integer),
        sa.Column("output_tokens", sa.Integer),
        sa.Column("error", sa.Text),
        sa.Column("decision", sa.String(30), nullable=False),
        sa.Column("decision_reason", sa.Text),
        sa.Column("real_utc", sa.DateTime, nullable=False),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
    )
    for c in ("task_id", "decision", "real_utc"):
        op.create_index(f"ix_interpretations_{c}", "interpretations", [c])


def downgrade() -> None:
    op.drop_table("interpretations")
    with op.batch_alter_table("notifications", recreate="always") as b:
        b.drop_index("ix_notifications_inbound_message_id")
        b.drop_column("inbound_message_id")
        b.alter_column("task_id", existing_type=sa.String(64), nullable=False)
    with op.batch_alter_table("tasks") as b:
        b.drop_column("actual_end_utc")
