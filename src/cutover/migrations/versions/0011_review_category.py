"""Phase 18: optional plan columns "Reviewed" and "Category" (INFORMATION ONLY).

tasks.review_status: 'Yes' | 'No'. Existing rows become 'No'. No rule reads it: readiness,
                     notifications, reminders, escalation, forecast and the readiness categories
                     ignore it (tests/test_review_category.py proves it).
tasks.category:      the plan's free-text Category (trimmed), NULL when blank or absent.

Revision ID: 0011_review_category
Revises: 0010_teams_replies
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_review_category"
down_revision = "0010_teams_replies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as b:
        b.add_column(sa.Column("review_status", sa.String(3), nullable=False, server_default="No"))
        b.add_column(sa.Column("category", sa.String(255), nullable=True))


def downgrade() -> None:
    # Plain DROP COLUMN, not batch mode (same reason as 0009: a batch drop rebuilds `tasks`, which
    # task_deps' foreign key forbids on SQLite). Works in place on SQLite 3.35+ and PostgreSQL.
    for col in ("category", "review_status"):
        op.drop_column("tasks", col)
