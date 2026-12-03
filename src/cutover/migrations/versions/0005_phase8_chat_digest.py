"""Phase 8: FR-14 overdue group chat (chat_posts + mock Teams store) and the FR-13
scheduled dashboard email (dashboard_digests).

Revision ID: 0005_phase8_chat_digest
Revises: 0004_phase7_forecast
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_phase8_chat_digest"
down_revision = "0004_phase7_forecast"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_posts",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.task_id"), nullable=False),
        sa.Column("episode", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("members_json", sa.Text, nullable=False),
        sa.Column("excluded_json", sa.Text),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("provider", sa.String(20)),
        sa.Column("chat_id", sa.String(255)),
        sa.Column("message_id", sa.String(255)),
        sa.Column("topic", sa.Text),
        sa.Column("body", sa.Text),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
        sa.Column("created_utc", sa.DateTime, nullable=False),
        sa.Column("updated_utc", sa.DateTime, nullable=False),
        sa.UniqueConstraint("task_id", "episode", "kind", name="uq_chat_post_key"),
    )
    op.create_index("ix_chat_posts_task_id", "chat_posts", ["task_id"])
    op.create_index("ix_chat_posts_state", "chat_posts", ["state"])
    op.create_index("ix_chat_posts_updated_utc", "chat_posts", ["updated_utc"])

    op.create_table(
        "mock_chats",
        sa.Column("chat_id", sa.String(255), primary_key=True),
        sa.Column("topic", sa.Text, nullable=False),
        sa.Column("members_json", sa.Text, nullable=False),
        sa.Column("task_id", sa.String(64)),
        sa.Column("external_key", sa.String(255), nullable=False, unique=True),
        sa.Column("real_utc", sa.DateTime, nullable=False),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
    )
    op.create_index("ix_mock_chats_task_id", "mock_chats", ["task_id"])

    op.create_table(
        "mock_chat_messages",
        sa.Column("message_id", sa.String(255), primary_key=True),
        sa.Column("chat_id", sa.String(255), sa.ForeignKey("mock_chats.chat_id"), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("real_utc", sa.DateTime, nullable=False),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
    )
    op.create_index("ix_mock_chat_messages_chat_id", "mock_chat_messages", ["chat_id"])

    op.create_table(
        "dashboard_digests",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("slot_key", sa.String(64), nullable=False, unique=True),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("recipients_json", sa.Text, nullable=False),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
        sa.Column("real_utc", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("dashboard_digests")
    op.drop_table("mock_chat_messages")
    op.drop_table("mock_chats")
    op.drop_table("chat_posts")
