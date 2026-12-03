"""Phase 9 (H4): the audit table `events` is append-only on PostgreSQL too.

0001 created SQLite triggers only. On PostgreSQL this adds a trigger function that
rejects UPDATE, DELETE and TRUNCATE on events. On SQLite it does nothing (the 0001
triggers already exist). In production also grant the app role only INSERT/SELECT on
events (see docs/AZURE_READINESS.md).

Revision ID: 0006_pg_append_only_events
Revises: 0005_phase8_chat_digest
"""

from __future__ import annotations

from alembic import context, op

revision = "0006_pg_append_only_events"
down_revision = "0005_phase8_chat_digest"
branch_labels = None
depends_on = None

_FUNCTION = """
CREATE OR REPLACE FUNCTION events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'events is append-only (audit trail)';
END;
$$ LANGUAGE plpgsql
"""
_TRIGGERS = (
    "CREATE TRIGGER events_no_update_delete BEFORE UPDATE OR DELETE ON events "
    "FOR EACH ROW EXECUTE FUNCTION events_append_only()",
    "CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON events "
    "FOR EACH STATEMENT EXECUTE FUNCTION events_append_only()",
)


def _is_postgresql() -> bool:
    if context.is_offline_mode():
        return context.get_context().dialect.name == "postgresql"
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    op.execute(_FUNCTION)
    for ddl in _TRIGGERS:
        op.execute(ddl)


def downgrade() -> None:
    if not _is_postgresql():
        return
    op.execute("DROP TRIGGER IF EXISTS events_no_truncate ON events")
    op.execute("DROP TRIGGER IF EXISTS events_no_update_delete ON events")
    op.execute("DROP FUNCTION IF EXISTS events_append_only()")
