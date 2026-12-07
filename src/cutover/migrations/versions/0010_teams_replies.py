"""Teams replies: chat_replies, mock_chat_messages sender/fetched, interpretations.channel.

chat_replies:          the agent-side copy of every inbound chat reply (what MockChatProvider and,
                       later, a Graph adapter hand over), the counterpart of `messages` for email.
                       task_id comes FROM THE THREAD (the agent's chat_posts row), never from text.
                       No foreign key: old cycles are deleted per table, like mock_chats (0008).
mock_chat_messages:    sender_email (NULL = posted by the agent) and fetched (handed to the agent).
interpretations:       channel 'email' | 'teams'; every existing row is 'email'.

Revision ID: 0010_teams_replies
Revises: 0009_summary_tasks
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_teams_replies"
down_revision = "0009_summary_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_replies",  # agent-side copy of inbound chat replies
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("message_id", sa.String(255), nullable=False, unique=True),
        sa.Column("chat_id", sa.String(255), nullable=False, index=True),
        sa.Column("chat_post_id", sa.Integer, nullable=True),  # the agent's thread
        sa.Column("task_id", sa.String(64), nullable=True, index=True),  # FROM THE THREAD
        sa.Column("sender", sa.String(320), nullable=False, index=True),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("sender_verified", sa.Boolean, nullable=False),
        sa.Column("real_utc", sa.DateTime, nullable=False, index=True),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
        sa.Column("cycle_id", sa.Integer, nullable=False, index=True))
    op.add_column("mock_chat_messages",
                  sa.Column("sender_email", sa.String(320), nullable=True))  # NULL = agent
    op.add_column("mock_chat_messages",
                  sa.Column("fetched", sa.Boolean, nullable=False, server_default=sa.false()))
    op.add_column("interpretations",
                  sa.Column("channel", sa.String(10), nullable=False, server_default="email"))
    op.create_index("ix_interpretations_channel", "interpretations", ["channel"])


def downgrade() -> None:
    # plain DROP COLUMN (SQLite 3.35+): no batch table rebuilds (FKs)
    op.drop_index("ix_interpretations_channel", table_name="interpretations")
    op.drop_column("interpretations", "channel")
    op.drop_column("mock_chat_messages", "fetched")
    op.drop_column("mock_chat_messages", "sender_email")
    op.drop_table("chat_replies")
