"""Phase 11: test cycles and the UI -> agent request queue.

test_cycles: one row per rehearsal. Exactly one is 'current'; a reset makes it 'old' and
opens a new one; deleting an old cycle's simulated data marks it 'deleted' (the row stays,
so the audit trail can always name the cycle). Existing data becomes cycle 1.

cycle_id on every table that holds simulated traffic or an idempotency key, and the
unique keys gain cycle_id: WHY - after a reset the follow-up episode restarts at 0 and the
same task/recipient/slot comes round again; without the cycle in the key, an old cycle's
row would silently suppress the new cycle's email (golden rule 5 must hold per cycle).

control_requests: the Test lab UI only inserts a request; the agent executes it under its
lease (the agent stays the only writer of runtime state).

No foreign key to test_cycles: SQLite cannot add an FK column in place, and rebuilding
mock_chats is impossible while mock_chat_messages rows reference it (foreign_keys=ON).
Cycles are never deleted, so an FK would protect nothing. For the same rebuild reason
mock_chats.cycle_id stays nullable in the database (the code always sets it).

Downgrade only works while no key is duplicated across cycles (i.e. one cycle).
Downgrade on SQLite needs version 3.35+ (the image has 3.46).

Revision ID: 0008_test_cycles
Revises: 0007_phase3b_mailbox
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_test_cycles"
down_revision = "0007_phase3b_mailbox"
branch_labels = None
depends_on = None

CYCLE_TABLES = ("messages", "notifications", "interpretations", "followups", "chat_posts",
                "mock_chats", "mock_chat_messages", "dashboard_digests")
# (table, unique constraint name - kept, its columns before cycle_id is prepended)
KEYS = (
    ("notifications", "uq_notification_key", ("task_id", "kind", "recipient", "sequence")),
    ("followups", "uq_followup_step", ("task_id", "episode", "step", "number")),
    ("chat_posts", "uq_chat_post_key", ("task_id", "episode", "kind")),
)
PG_DIGEST_SLOT_UNIQUE = "dashboard_digests_slot_key_key"  # PostgreSQL's name for the unnamed UNIQUE


def _dialect() -> str:
    return op.get_context().dialect.name


def _digests_table(*, slot_unique: bool) -> sa.Table:
    """dashboard_digests described by hand, so SQLite batch mode copies from this instead of
    reflecting: an unnamed UNIQUE can be neither dropped nor created by name.
    slot_unique=False (upgrade): no UNIQUE(slot_key), with the cycle_id index.
    slot_unique=True (downgrade): the 0007 UNIQUE(slot_key) back; cycle_id is then dropped."""
    return sa.Table(
        "dashboard_digests", sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("slot_key", sa.String(64), nullable=False, unique=slot_unique),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("recipients_json", sa.Text, nullable=False),
        sa.Column("sim_utc", sa.DateTime, nullable=False),
        sa.Column("real_utc", sa.DateTime, nullable=False),
        sa.Column("cycle_id", sa.Integer, nullable=True),
        *([] if slot_unique else [sa.Index("ix_dashboard_digests_cycle_id", "cycle_id")]),
    )


def upgrade() -> None:
    op.create_table(
        "test_cycles",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("state", sa.String(20), nullable=False),  # current | old | deleted
        sa.Column("label", sa.String(100)),
        sa.Column("started_real_utc", sa.DateTime, nullable=False),
        sa.Column("started_by", sa.String(100), nullable=False),
        sa.Column("ended_real_utc", sa.DateTime),
        # events.id >= this belong to the cycle (events itself is append-only: never tagged)
        sa.Column("first_event_id", sa.Integer),
        sa.Column("deleted_real_utc", sa.DateTime),
        sa.Column("deleted_counts_json", sa.Text),
    )
    op.create_index("ix_test_cycles_state", "test_cycles", ["state"])
    # Cycle 1 = everything so far; it started with the first audit event (or now on an empty DB).
    op.execute("INSERT INTO test_cycles (id, state, label, started_real_utc, started_by, first_event_id) "
               "VALUES (1, 'current', 'Cycle 1 (before test cycles)', "
               "COALESCE((SELECT MIN(real_utc) FROM events), CURRENT_TIMESTAMP), 'migration', NULL)")

    op.create_table(
        "control_requests",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("params_json", sa.Text, nullable=False),
        sa.Column("payload", sa.LargeBinary),  # uploaded .xlsx (size-capped in code)
        sa.Column("payload_name", sa.String(255)),
        sa.Column("requested_by", sa.String(100), nullable=False),
        sa.Column("requested_real_utc", sa.DateTime, nullable=False),
        sa.Column("state", sa.String(20), nullable=False),  # pending | running | done | failed | refused
        sa.Column("started_real_utc", sa.DateTime),
        sa.Column("finished_real_utc", sa.DateTime),
        sa.Column("result_json", sa.Text),
    )
    op.create_index("ix_control_requests_state", "control_requests", ["state"])
    op.create_index("ix_control_requests_requested_real_utc", "control_requests", ["requested_real_utc"])

    for t in CYCLE_TABLES:  # add nullable, backfill, then tighten (SQLite: ADD COLUMN cannot be NOT NULL)
        op.add_column(t, sa.Column("cycle_id", sa.Integer, nullable=True))
        op.execute(f"UPDATE {t} SET cycle_id = 1")
        op.create_index(f"ix_{t}_cycle_id", t, ["cycle_id"])

    for t in ("messages", "interpretations", "mock_chat_messages"):
        with op.batch_alter_table(t) as b:
            b.alter_column("cycle_id", existing_type=sa.Integer, nullable=False)
    for t, name, cols in KEYS:
        with op.batch_alter_table(t) as b:
            b.alter_column("cycle_id", existing_type=sa.Integer, nullable=False)
            b.drop_constraint(name, type_="unique")
            b.create_unique_constraint(name, ["cycle_id", *cols])
    if _dialect() == "sqlite":
        with op.batch_alter_table("dashboard_digests", copy_from=_digests_table(slot_unique=False),
                                  recreate="always") as b:
            b.alter_column("cycle_id", existing_type=sa.Integer, nullable=False)
            b.create_unique_constraint("uq_digest_slot", ["cycle_id", "slot_key"])
    else:
        op.drop_constraint(PG_DIGEST_SLOT_UNIQUE, "dashboard_digests", type_="unique")
        op.alter_column("dashboard_digests", "cycle_id", existing_type=sa.Integer, nullable=False)
        op.create_unique_constraint("uq_digest_slot", "dashboard_digests", ["cycle_id", "slot_key"])


def downgrade() -> None:
    if _dialect() == "sqlite":
        with op.batch_alter_table("dashboard_digests", copy_from=_digests_table(slot_unique=True),
                                  recreate="always") as b:
            b.drop_column("cycle_id")
    else:
        op.drop_constraint("uq_digest_slot", "dashboard_digests", type_="unique")
        op.drop_index("ix_dashboard_digests_cycle_id", "dashboard_digests")
        op.drop_column("dashboard_digests", "cycle_id")
        op.create_unique_constraint(PG_DIGEST_SLOT_UNIQUE, "dashboard_digests", ["slot_key"])
    for t, name, cols in KEYS:
        with op.batch_alter_table(t) as b:
            b.drop_constraint(name, type_="unique")
            b.create_unique_constraint(name, list(cols))
    for t in CYCLE_TABLES:
        if t == "dashboard_digests":
            continue  # handled above
        op.drop_index(f"ix_{t}_cycle_id", t)
        if t == "mock_chats" and _dialect() == "sqlite":
            # No rebuild: mock_chat_messages rows reference mock_chats (foreign_keys=ON).
            # SQLite >= 3.35 drops an unindexed, unconstrained column in place.
            op.execute("ALTER TABLE mock_chats DROP COLUMN cycle_id")
            continue
        with op.batch_alter_table(t) as b:
            b.drop_column("cycle_id")
    op.drop_table("control_requests")
    op.drop_table("test_cycles")
