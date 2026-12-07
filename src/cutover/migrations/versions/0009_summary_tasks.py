"""Phase 12: summary tasks (optional plan columns "Parent Task ID" / "Completion Mode").

tasks.parent_id:              the parent's Task ID (NULL = top level). No foreign key on purpose:
                              tasks are never deleted (a removed parent stays) and SQLite cannot
                              add an FK column in place.
tasks.completion_mode:        'Auto' | 'Manual'. Existing rows become 'Manual' (no automation).
tasks.auto_completed_sim_utc: set when the code (system:auto-complete) completed a summary task;
                              only then may a reopened child put the parent On Hold - Manager.

Revision ID: 0009_summary_tasks
Revises: 0008_test_cycles
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_summary_tasks"
down_revision = "0008_test_cycles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tasks") as b:
        b.add_column(sa.Column("parent_id", sa.String(64), nullable=True))
        b.add_column(sa.Column("completion_mode", sa.String(10), nullable=False, server_default="Manual"))
        b.add_column(sa.Column("auto_completed_sim_utc", sa.DateTime(), nullable=True))
        b.create_index("ix_tasks_parent_id", ["parent_id"])


def downgrade() -> None:
    # Not batch mode: on SQLite a batch drop rebuilds `tasks`, which task_deps (FK, foreign_keys=ON)
    # forbids. Plain DROP COLUMN works in place (SQLite 3.35+, the image has 3.46) and on PostgreSQL.
    op.drop_index("ix_tasks_parent_id", table_name="tasks")
    for col in ("auto_completed_sim_utc", "completion_mode", "parent_id"):
        op.drop_column("tasks", col)
