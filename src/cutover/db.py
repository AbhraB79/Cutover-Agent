"""Database access: engine setup, tables and tiny helpers.

WHY SQLite in WAL mode: the agent writes while the UI reads from another
container. WAL lets readers and one writer work at the same time without
"database is locked" errors. The same SQLAlchemy models run on PostgreSQL later.

All datetimes are stored as naive UTC (SQLite has no timezone type);
convert to TIMEZONE only for display.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    false,
    select,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class Heartbeat(Base):
    """One row per agent loop iteration: proves the agent is alive."""

    __tablename__ = "heartbeat"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    simulated_utc: Mapped[datetime] = mapped_column(DateTime)
    host: Mapped[str] = mapped_column(String(255))
    pid: Mapped[int] = mapped_column(Integer)
    loop_count: Mapped[int] = mapped_column(Integer)


class AppState(Base):
    """Small key/value store for runtime switches shared by agent and UI
    (clock offset now; pause flag later)."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(String(1000))
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class Task(Base):
    """One cutover task. Plan-owned fields are refreshed on every import; status,
    percent_complete and comments come from the plan only when the task is first
    created. After that the agent/Cutover Manager own them in the DB."""

    __tablename__ = "tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(Text, default="")
    sheet_row: Mapped[int | None] = mapped_column(Integer)
    row_no: Mapped[int | None] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(String(255))
    system: Mapped[str | None] = mapped_column(String(255))
    phase: Mapped[str | None] = mapped_column(String(100))
    assigned_to: Mapped[str | None] = mapped_column(String(255))
    backup: Mapped[str | None] = mapped_column(String(255))
    primary_email: Mapped[str | None] = mapped_column(String(320))
    backup_email: Mapped[str | None] = mapped_column(String(320))
    support_team_email: Mapped[str | None] = mapped_column(String(320))
    predecessors_raw: Mapped[str | None] = mapped_column(Text)
    planned_start_utc: Mapped[datetime | None] = mapped_column(DateTime)
    planned_end_utc: Mapped[datetime | None] = mapped_column(DateTime)
    duration_min: Mapped[int | None] = mapped_column(Integer)
    stream: Mapped[str | None] = mapped_column(String(255))
    team: Mapped[str | None] = mapped_column(String(255))
    extra_teams: Mapped[str | None] = mapped_column(String(500))  # informational, "; "-joined
    plan: Mapped[str | None] = mapped_column(String(255))
    critical: Mapped[bool] = mapped_column(Boolean, default=False)
    # quarantined tasks must never become ready (bad predecessor, cycle, duplicate ID)
    quarantined: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    quarantine_reason: Mapped[str | None] = mapped_column(Text)
    removed: Mapped[bool] = mapped_column(Boolean, default=False)  # gone from the latest plan
    # Phase 12 summary tasks (plan-owned): parent Task ID (None = top level) and Auto | Manual
    parent_id: Mapped[str | None] = mapped_column(String(64), index=True)
    completion_mode: Mapped[str] = mapped_column(String(10), default="Manual", server_default="Manual")
    # Phase 18: plan columns "Reviewed" / "Category", INFORMATION ONLY (no rule reads them)
    review_status: Mapped[str] = mapped_column(String(3), default="No", server_default="No")
    category: Mapped[str | None] = mapped_column(String(255))
    # runtime (DB-owned after creation)
    status: Mapped[str] = mapped_column(String(50), default="Not Started", index=True)
    percent_complete: Mapped[float | None] = mapped_column(Float)
    comments: Mapped[str | None] = mapped_column(Text)
    actual_end_utc: Mapped[datetime | None] = mapped_column(DateTime)  # set when a reply completes it (FR-06)
    # FR-11 forecast: simulated time of the first move to In Progress (reply or override)
    actual_start_utc: Mapped[datetime | None] = mapped_column(DateTime)
    # FR-05 follow-ups: when the agent emailed the assignee (simulated time), and the current
    # follow-up episode (a Cutover Manager status override starts a new one).
    ready_notified_sim_utc: Mapped[datetime | None] = mapped_column(DateTime)
    followup_episode: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Phase 12: set when system:auto-complete completed this summary task (cleared by any other change)
    auto_completed_sim_utc: Mapped[datetime | None] = mapped_column(DateTime)
    created_utc: Mapped[datetime] = mapped_column(DateTime)
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class TaskDep(Base):
    """task_id cannot start before depends_on is completed."""

    __tablename__ = "task_deps"

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), primary_key=True)
    depends_on: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), primary_key=True)


class Person(Base):
    __tablename__ = "people"

    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    manager_email: Mapped[str | None] = mapped_column(String(320))
    level: Mapped[str | None] = mapped_column(String(50))
    role: Mapped[str | None] = mapped_column(String(100))
    # FR-11 escalation: the stream a 'Workstream Lead' leads (matches Task.stream, case-insensitive)
    stream: Mapped[str | None] = mapped_column(String(255))


class SupportTeam(Base):
    __tablename__ = "support_teams"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    email: Mapped[str] = mapped_column(String(320))


class PlanImport(Base):
    """One row per import attempt (successful or not), with the full report as JSON."""

    __tablename__ = "plan_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    source: Mapped[str] = mapped_column(String(500))
    actor: Mapped[str] = mapped_column(String(100))
    ok: Mapped[bool] = mapped_column(Boolean)
    strict: Mapped[bool] = mapped_column(Boolean)
    report_json: Mapped[str] = mapped_column(Text)


class Event(Base):
    """Append-only audit trail (golden rule 4). Never updated or deleted:
    SQLite triggers created in init_db() reject UPDATE and DELETE."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    actor: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(50))
    entity_id: Mapped[str | None] = mapped_column(String(100), index=True)
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)


class Message(Base):
    """Every email in or out (mock mailbox, and a local copy for real providers).

    Body text is UNTRUSTED data (golden rule 3): store and display it, never execute it.
    """

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    direction: Mapped[str] = mapped_column(String(3), index=True)  # "in" | "out"
    provider: Mapped[str] = mapped_column(String(20))
    message_id: Mapped[str] = mapped_column(String(255), unique=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(255))
    from_addr: Mapped[str] = mapped_column(String(320), index=True)
    to_addr: Mapped[str | None] = mapped_column(String(320), index=True)
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)  # from the [CUT:] tag
    auto_submitted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Phase 3b: 'auto_reply' (out-of-office, RFC 3834 auto-replied) or 'auto_generated'; None = a person
    auto_kind: Mapped[str | None] = mapped_column(String(20))
    spf: Mapped[str | None] = mapped_column(String(20))
    dkim: Mapped[str | None] = mapped_column(String(20))
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)  # stored, never delivered
    fetched: Mapped[bool] = mapped_column(Boolean, default=False)  # inbound handed to the agent
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class MailboxCursor(Base):
    """Phase 3b: the last IMAP UID looked at per folder (golden rule 8).

    WHY a high-water mark instead of a row per message: mail we must not process
    (untagged, not allow-listed) leaves no trace at all in the database. Processed mail
    is recorded in `messages` (unique Message-ID) in the same transaction that moves
    the cursor, so a restart neither repeats nor skips a message.
    UIDVALIDITY changes when the server renumbers the folder: then we rescan.
    """

    __tablename__ = "mailbox_cursor"

    folder: Mapped[str] = mapped_column(String(255), primary_key=True)
    uidvalidity: Mapped[int] = mapped_column(BigInteger)
    last_uid: Mapped[int] = mapped_column(BigInteger)
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class Notification(Base):
    """One row per intended notification. The unique key is what makes sending
    idempotent (golden rule 5): a second loop or a restart finds the row and stops.
    The key includes the test cycle (Phase 11), so an old cycle never suppresses a new one.

    state: reserved (committed BEFORE sending) -> sent | failed;
           skipped (not allow-listed / guard refused) and dry_run may later upgrade.
    A row left 'reserved' means the agent stopped mid-send: it is never resent
    automatically (at-most-once); the Cutover Manager can Resend from the inbox.

    Reply-driven notifications (escalation, support, backup handover, manager info)
    use sequence = interpretations.id and link the reply via inbound_message_id.
    task_id is NULL only for escalations of replies that matched no task.
    """

    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("cycle_id", "task_id", "kind", "recipient", "sequence",
                                       name="uq_notification_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("tasks.task_id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # ready | escalation | support | backup_handover | manager_info
    recipient: Mapped[str] = mapped_column(String(320))
    sequence: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(String(20))
    message_id: Mapped[str | None] = mapped_column(String(255))  # provider id once sent / dry-run copy
    inbound_message_id: Mapped[str | None] = mapped_column(String(255), index=True)  # the reply that caused it
    created_utc: Mapped[datetime] = mapped_column(DateTime)
    updated_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class Followup(Base):
    """One fired step of the FR-05/FR-04/FR-11 follow-up ladder (reminder n, backup,
    workstream_lead, manager, leadership).

    The unique key (cycle_id, task_id, episode, step, number) is what makes follow-ups idempotent:
    a restart, a second loop or the UI button can never fire the same step twice in a test cycle.
    Times are SIMULATED time (naive UTC), so time travel drives the ladder.
    outcome: reserved -> sent | failed; or skipped | dry_run | no_backup | no_contact.
    """

    __tablename__ = "followups"
    __table_args__ = (UniqueConstraint("cycle_id", "task_id", "episode", "step", "number",
                                       name="uq_followup_step"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), index=True)
    episode: Mapped[int] = mapped_column(Integer)
    step: Mapped[str] = mapped_column(String(20))  # reminder | backup | workstream_lead | manager | leadership
    number: Mapped[int] = mapped_column(Integer)
    due_sim_utc: Mapped[datetime] = mapped_column(DateTime)
    fired_sim_utc: Mapped[datetime] = mapped_column(DateTime)
    recipient: Mapped[str | None] = mapped_column(Text)  # ", "-joined when a step has several recipients
    outcome: Mapped[str] = mapped_column(String(20))
    notification_id: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    real_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class Interpretation(Base):
    """One row per processed inbound message (FR-06..08): what the LLM read (if it was
    asked at all) and what deterministic code decided. The unique message_id is what
    makes reply processing happen once, even across restarts."""

    __tablename__ = "interpretations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_id: Mapped[str] = mapped_column(String(255), unique=True)  # messages.message_id (inbound)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    sender: Mapped[str] = mapped_column(String(320))
    intent: Mapped[str | None] = mapped_column(String(30))  # None when the LLM was not called
    confidence: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[str | None] = mapped_column(Text)
    evidence_quote: Mapped[str | None] = mapped_column(Text)
    issue_description: Mapped[str | None] = mapped_column(Text)
    suggested_support_team: Mapped[str | None] = mapped_column(String(255))
    available_from: Mapped[str | None] = mapped_column(String(255))
    evidence_ok: Mapped[bool | None] = mapped_column(Boolean)
    model: Mapped[str | None] = mapped_column(String(100))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(String(30), index=True)
    decision_reason: Mapped[str | None] = mapped_column(Text)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)
    # Teams replies: 'email' | 'teams' (the same pipeline decides both; only the intake differs)
    channel: Mapped[str] = mapped_column(String(10), default="email", server_default="email", index=True)


class ChatReply(Base):
    """Agent-side copy of one inbound Teams chat reply (the email counterpart is `messages`).

    task_id and chat_post_id come from the agent's own chat_posts row for the provider's chat
    id (the thread), NEVER from the reply text. Body text is UNTRUSTED data (golden rule 3).
    """

    __tablename__ = "chat_replies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(20))
    message_id: Mapped[str] = mapped_column(String(255), unique=True)
    chat_id: Mapped[str] = mapped_column(String(255), index=True)
    chat_post_id: Mapped[int | None] = mapped_column(Integer)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    sender: Mapped[str] = mapped_column(String(320), index=True)
    body: Mapped[str] = mapped_column(Text)
    sender_verified: Mapped[bool] = mapped_column(Boolean)
    real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class ChatPost(Base):
    """FR-14 overdue group chat: one row per (cycle, task, episode, kind) - the idempotency key.

    Reserved (committed) BEFORE the provider is called, like notifications: a restart
    finds the row and never creates the chat twice. state: reserved -> sent | failed;
    or skipped (nobody allow-listed / guard refused) | dry_run.
    members_json: who was asked into the chat; excluded_json: who was left out and why.
    """

    __tablename__ = "chat_posts"
    __table_args__ = (UniqueConstraint("cycle_id", "task_id", "episode", "kind", name="uq_chat_post_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.task_id"), index=True)
    episode: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(30))  # overdue_chat
    members_json: Mapped[str] = mapped_column(Text)
    excluded_json: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(String(20))
    chat_id: Mapped[str | None] = mapped_column(String(255))
    message_id: Mapped[str | None] = mapped_column(String(255))
    topic: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)  # what was (or would be) posted
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    created_utc: Mapped[datetime] = mapped_column(DateTime)
    updated_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class MockChat(Base):
    """The mock 'Teams' (ChatProvider=mock): a group chat. Shown on the Simulated Teams page."""

    __tablename__ = "mock_chats"

    chat_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    topic: Mapped[str] = mapped_column(Text)
    members_json: Mapped[str] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    external_key: Mapped[str] = mapped_column(String(255), unique=True)
    real_utc: Mapped[datetime] = mapped_column(DateTime)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int | None] = mapped_column(Integer, index=True)  # nullable in the DB only: see migration 0008


class MockChatMessage(Base):
    """One message in a mock chat. Body text is data, displayed as plain text."""

    __tablename__ = "mock_chat_messages"

    message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    chat_id: Mapped[str] = mapped_column(ForeignKey("mock_chats.chat_id"), index=True)
    body: Mapped[str] = mapped_column(Text)
    sender_email: Mapped[str | None] = mapped_column(String(320))  # NULL = posted by the agent
    fetched: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    real_utc: Mapped[datetime] = mapped_column(DateTime)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


class DashboardDigest(Base):
    """FR-13 scheduled dashboard email: one row per (test cycle, slot) - the idempotency key.

    slot_key is 'slot:<UTC slot start>' for the DASHBOARD_EMAIL_INTERVAL_MIN schedule, or
    'manual:<sim time>' for the Cutover Manager's 'send now'. The rendered body is stored
    so a Resend reproduces the same point-in-time report. Emails go through the normal
    notifications (kind dashboard_digest, sequence = this id, task_id NULL).
    """

    __tablename__ = "dashboard_digests"
    __table_args__ = (UniqueConstraint("cycle_id", "slot_key", name="uq_digest_slot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slot_key: Mapped[str] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(20))  # scheduled | manual
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    recipients_json: Mapped[str] = mapped_column(Text)
    sim_utc: Mapped[datetime] = mapped_column(DateTime)
    real_utc: Mapped[datetime] = mapped_column(DateTime)
    cycle_id: Mapped[int] = mapped_column(Integer, index=True)  # test cycle (filled by _fill_cycle_id)


# test_cycles.state
CYCLE_CURRENT, CYCLE_OLD, CYCLE_DELETED = "current", "old", "deleted"


class TestCycle(Base):
    """One rehearsal (Phase 11). Exactly one is 'current'; a reset makes it 'old' and opens a new
    one. Deleting an old cycle's simulated data marks it 'deleted': the row stays so audit events
    can always name the cycle. Audit events are never tagged (append-only): a cycle owns the
    events with id >= first_event_id (NULL = from the beginning, cycle 1)."""

    __tablename__ = "test_cycles"
    __test__ = False  # not a pytest test class despite the name

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    state: Mapped[str] = mapped_column(String(20), index=True)
    label: Mapped[str | None] = mapped_column(String(100))
    started_real_utc: Mapped[datetime] = mapped_column(DateTime)
    started_by: Mapped[str] = mapped_column(String(100))
    ended_real_utc: Mapped[datetime | None] = mapped_column(DateTime)
    first_event_id: Mapped[int | None] = mapped_column(Integer)
    deleted_real_utc: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_counts_json: Mapped[str | None] = mapped_column(Text)


class ControlRequest(Base):
    """A Test lab action the UI asked for; the agent executes it under its lease (Phase 11).

    WHY a queue: the agent stays the only writer of runtime state, and nothing a request does
    can race with a send in the same tick. The agent re-checks every safety rule itself, so a
    forged row cannot bypass them. state: pending -> running -> done | failed | refused.
    """

    __tablename__ = "control_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(30))
    params_json: Mapped[str] = mapped_column(Text)
    payload: Mapped[bytes | None] = mapped_column(LargeBinary)  # uploaded .xlsx (size-capped in code)
    payload_name: Mapped[str | None] = mapped_column(String(255))
    requested_by: Mapped[str] = mapped_column(String(100))
    requested_real_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    state: Mapped[str] = mapped_column(String(20), index=True)
    started_real_utc: Mapped[datetime | None] = mapped_column(DateTime)
    finished_real_utc: Mapped[datetime | None] = mapped_column(DateTime)
    result_json: Mapped[str | None] = mapped_column(Text)


class ClientSetting(Base):
    """v0.23 Admin tab: one client setting (migration 0012). Only keys in
    engine/client_settings.EDITABLE are ever read or written; precedence DB > .env > safe default."""

    __tablename__ = "client_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(100))
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class ClientSecret(Base):
    """v0.23 secret store (adapters/secret_store.DbSecretStore): Fernet ciphertext only, never plain text.
    key_fingerprint tells a value stored under an older key apart (it then reads as unavailable)."""

    __tablename__ = "client_secrets"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    key_fingerprint: Mapped[str] = mapped_column(String(16))
    updated_by: Mapped[str] = mapped_column(String(100))
    updated_utc: Mapped[datetime] = mapped_column(DateTime)


class AllowlistUpload(Base):
    """v0.23 allow-list history: one row per applied upload ('replace') or 'revert_to_env'. The latest
    row decides the effective list's source (engine/allowlist.effective_allowlist). Counts only."""

    __tablename__ = "allowlist_uploads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uploaded_utc: Mapped[datetime] = mapped_column(DateTime, index=True)
    uploaded_by: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(20))
    file_sha256: Mapped[str | None] = mapped_column(String(64))
    rows_read: Mapped[int] = mapped_column(Integer, default=0)
    valid_count: Mapped[int] = mapped_column(Integer, default=0)
    invalid_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    added_count: Mapped[int] = mapped_column(Integer, default=0)
    removed_count: Mapped[int] = mapped_column(Integer, default=0)
    total_after: Mapped[int] = mapped_column(Integer, default=0)


class AllowlistEntry(Base):
    """v0.23: one address of the Admin-uploaded allow-list (replaced as a whole on every upload)."""

    __tablename__ = "allowlist_entries"

    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    upload_id: Mapped[int] = mapped_column(ForeignKey("allowlist_uploads.id"))
    added_utc: Mapped[datetime] = mapped_column(DateTime)


# Every table with simulated traffic or an idempotency key (migration 0008).
CYCLE_MODELS: tuple[type[Base], ...] = (Message, Notification, Interpretation, Followup, ChatPost, MockChat,
                                        MockChatMessage, DashboardDigest, ChatReply)


def current_cycle_id(session: Session) -> int:
    """The id of the current test cycle. Migration 0008 creates cycle 1, so None means a broken DB."""
    with session.no_autoflush:
        cid = session.scalar(select(TestCycle.id).where(TestCycle.state == CYCLE_CURRENT)
                             .order_by(TestCycle.id.desc()).limit(1))
    if cid is None:
        raise RuntimeError("no current test cycle; run the migrations (init_db)")
    return cid


def cycle_event_floor(session: Session) -> int | None:
    """Lowest events.id that belongs to the current test cycle (None = from the beginning, cycle 1).

    WHY: events is append-only and never tagged with a cycle; a cycle owns the events with
    id >= its first_event_id (the 'test_cycle_started' event). Ids only grow, so this is exact.
    """
    with session.no_autoflush:
        return session.scalar(select(TestCycle.first_event_id).where(TestCycle.id == current_cycle_id(session)))


@event.listens_for(Session, "before_flush")
def _fill_cycle_id(session: Session, _ctx, _instances) -> None:  # noqa: ANN001
    """New rows of CYCLE_MODELS without a cycle_id join the current cycle.

    WHY one hook instead of setting it at every insert site: a forgotten site would put a row
    in no cycle (or the wrong one) and could break idempotency across resets. An explicit
    cycle_id is never overwritten. Raw SQL inserts bypass this and fail on NOT NULL instead.
    """
    new = [o for o in session.new if isinstance(o, CYCLE_MODELS) and o.cycle_id is None]
    if new:
        cid = current_cycle_id(session)
        for o in new:
            o.cycle_id = cid


def utcnow_naive() -> datetime:
    """Real wall-clock UTC for row bookkeeping (not engine logic: use Clock there)."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Convert an aware datetime to the naive-UTC form we store."""
    if dt.tzinfo is None:
        raise ValueError("expected a timezone-aware datetime")
    return dt.astimezone(UTC).replace(tzinfo=None)


def make_engine(url: str) -> Engine:
    """Create an engine; for SQLite enable WAL, a busy timeout and FK checks."""
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    if is_sqlite and parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, future=True, hide_parameters=True)  # no message text in error logs

    if is_sqlite:

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def make_readonly_engine(url: str) -> Engine:
    """An engine that physically cannot write (chatbot and dashboard, FR-10/12/13).

    WHY at the database level: the read-only rule must not depend on our own code
    being bug-free. SQLite opens the file with mode=ro plus PRAGMA query_only, so any
    INSERT/UPDATE/DELETE fails. (PostgreSQL later: a read-only role / transaction.)
    In-memory SQLite has no file to share, so it is only marked query_only.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return create_engine(url, future=True, hide_parameters=True,
                             execution_options={"postgresql_readonly": True})
    if parsed.database and parsed.database != ":memory:":
        path = Path(parsed.database).resolve().as_posix()
        engine = create_engine(f"sqlite:///file:{path}?mode=ro&uri=true", future=True, hide_parameters=True)
    else:
        engine = create_engine(url, future=True, hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _readonly_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA query_only=ON")
        cur.close()

    return engine


def init_db(engine: Engine) -> None:
    """Bring the schema to the latest Alembic revision. Safe to call from both containers.

    WHY Alembic: create_all() only adds missing tables, never columns, so an existing
    /data/cutover.db would silently miss new fields. Imported lazily so plain model
    imports stay light.
    """
    from cutover.migrate import upgrade_to_head

    upgrade_to_head(engine)


def latest_heartbeat(session: Session) -> Heartbeat | None:
    return session.scalars(select(Heartbeat).order_by(Heartbeat.id.desc()).limit(1)).first()


def get_state(session: Session, key: str, default: str | None = None) -> str | None:
    row = session.get(AppState, key)
    return row.value if row else default


def set_state(session: Session, key: str, value: str) -> None:
    """Upsert a key; caller commits."""
    row = session.get(AppState, key)
    if row is None:
        session.add(AppState(key=key, value=value, updated_utc=utcnow_naive()))
    else:
        row.value = value
        row.updated_utc = utcnow_naive()


# --- audit -------------------------------------------------------------------


def to_json(value: Any) -> str | None:
    """JSON for event payloads; datetimes as ISO strings."""
    if value is None:
        return None
    return json.dumps(value, default=lambda o: o.isoformat() if isinstance(o, date | datetime) else str(o))


def record_event(
    session: Session,
    *,
    actor: str,
    event_type: str,
    sim_utc: datetime,
    entity_type: str | None = None,
    entity_id: str | None = None,
    before: Any = None,
    after: Any = None,
    reason: str | None = None,
    real_utc: datetime | None = None,
) -> Event:
    """Append one audit event (caller commits). sim_utc = simulated time, naive UTC."""
    ev = Event(real_utc=real_utc or utcnow_naive(), sim_utc=sim_utc, actor=actor, event_type=event_type,
               entity_type=entity_type, entity_id=entity_id, before_json=to_json(before),
               after_json=to_json(after), reason=reason)
    session.add(ev)
    return ev


# --- global pause flag (golden rule 4) ---------------------------------------

PAUSED_KEY = "paused"
# Why the agent is paused, when it was not a person: shown as a red banner in the UI
# until the Cutover Manager resumes (every pause/resume clears it).
PAUSE_CAUSE_KEY = "pause_cause"
PAUSE_CAUSE_CIRCUIT_BREAKER = "circuit_breaker"


def is_paused(session: Session) -> bool:
    """Absent key = not paused."""
    return get_state(session, PAUSED_KEY, "false") == "true"


def pause_cause(session: Session) -> str | None:
    """'circuit_breaker' while an automatic pause is in force, else None."""
    return (get_state(session, PAUSE_CAUSE_KEY, "") or None) if is_paused(session) else None


def set_paused(session: Session, paused: bool, *, actor: str, reason: str, sim_utc: datetime) -> bool:
    """Set the pause flag with an audit event; returns True if it changed. Caller commits."""
    if not reason or not reason.strip():
        raise ValueError("a reason is required to pause or resume")
    before = is_paused(session)
    if before == paused:
        return False
    set_state(session, PAUSED_KEY, "true" if paused else "false")
    set_state(session, PAUSE_CAUSE_KEY, "")
    record_event(session, actor=actor, event_type="pause_on" if paused else "pause_off", sim_utc=sim_utc,
                 entity_type="control", entity_id=PAUSED_KEY, before={"paused": before},
                 after={"paused": paused}, reason=reason.strip())
    return True
