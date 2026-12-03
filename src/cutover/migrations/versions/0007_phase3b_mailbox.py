"""Phase 3b: real mailbox (SMTP/IMAP). The IMAP read cursor per folder and the kind
of automatic mail (out-of-office vs other) on stored messages.

Revision ID: 0007_phase3b_mailbox
Revises: 0006_pg_append_only_events
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_phase3b_mailbox"
down_revision = "0006_pg_append_only_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mailbox_cursor",
        sa.Column("folder", sa.String(255), primary_key=True),
        sa.Column("uidvalidity", sa.BigInteger, nullable=False),
        sa.Column("last_uid", sa.BigInteger, nullable=False),
        sa.Column("updated_utc", sa.DateTime, nullable=False),
    )
    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("auto_kind", sa.String(20)))


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_column("auto_kind")
    op.drop_table("mailbox_cursor")
