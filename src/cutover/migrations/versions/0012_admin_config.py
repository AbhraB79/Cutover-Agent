"""v0.23 Admin tab (Client Configurability 1a): client settings, secrets, allow-list upload. ADDITIVE ONLY.

client_settings:   key/value of the Admin-editable client settings (engine/client_settings.EDITABLE).
client_secrets:    Fernet ciphertext of client secrets (adapters/secret_store.py); never plain text.
allowlist_uploads: history of allow-list uploads / reverts (who, when, counts; no addresses).
allowlist_entries: the Admin-uploaded allow-list (replaced as a whole).

No existing table or column changes: with these tables empty, everything behaves as at 0011.

Revision ID: 0012_admin_config
Revises: 0011_review_category
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_admin_config"
down_revision = "0011_review_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
        sa.Column("updated_by", sa.String(100), nullable=False),
        sa.Column("updated_utc", sa.DateTime, nullable=False),
    )
    op.create_table(
        "client_secrets",
        sa.Column("name", sa.String(100), primary_key=True),
        sa.Column("ciphertext", sa.Text, nullable=False),
        sa.Column("key_fingerprint", sa.String(16), nullable=False),
        sa.Column("updated_by", sa.String(100), nullable=False),
        sa.Column("updated_utc", sa.DateTime, nullable=False),
    )
    op.create_table(
        "allowlist_uploads",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("uploaded_utc", sa.DateTime, nullable=False),
        sa.Column("uploaded_by", sa.String(100), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=True),
        sa.Column("rows_read", sa.Integer, nullable=False),
        sa.Column("valid_count", sa.Integer, nullable=False),
        sa.Column("invalid_count", sa.Integer, nullable=False),
        sa.Column("duplicate_count", sa.Integer, nullable=False),
        sa.Column("added_count", sa.Integer, nullable=False),
        sa.Column("removed_count", sa.Integer, nullable=False),
        sa.Column("total_after", sa.Integer, nullable=False),
    )
    op.create_index("ix_allowlist_uploads_uploaded_utc", "allowlist_uploads", ["uploaded_utc"])
    op.create_table(
        "allowlist_entries",
        sa.Column("email", sa.String(254), primary_key=True),
        sa.Column("upload_id", sa.Integer, sa.ForeignKey("allowlist_uploads.id"), nullable=False),
        sa.Column("added_utc", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("allowlist_entries")
    op.drop_index("ix_allowlist_uploads_uploaded_utc", table_name="allowlist_uploads")
    op.drop_table("allowlist_uploads")
    op.drop_table("client_secrets")
    op.drop_table("client_settings")
