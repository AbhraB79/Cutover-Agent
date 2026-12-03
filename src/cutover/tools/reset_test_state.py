"""TEST-ONLY: reset the runtime state to "plan freshly imported" between rehearsals.

    docker compose stop agent
    docker compose run --rm agent python -m cutover.tools.reset_test_state
    docker compose start agent

What it does, in this order (exit 0 = done, 1 = failed half-way, 2 = refused):
  1. guards: refuses unless DRY_RUN=true and mail/chat providers are the mocks (both can be
     overridden with --i-know-this-is-poc); refuses while an agent holds the lease (--force);
     SQLite only; the plan file must exist;
  2. backs up the database (online, integrity-checked) and the plan Excel into --dest
     (default /data/backups = host data/backups) as reset-<UTC stamp>.*;
  3. in ONE database transaction: deletes notifications, follow-ups, replies and their
     interpretations, the mock inbox, mock Teams, chat posts, digests, the IMAP cursor and
     the audit events; resets every task to Not Started (no % complete, actual dates,
     follow-up episode or agent notes); clock offset 0; forecast alert state cleared;
     then writes ONE 'test_state_reset' audit event;
  4. resets the plan Excel: Status Not Started, % Complete 0, agent notes removed from
     Comments, for every row with a Task ID. Planned dates are not touched.

Kept: migrations, People, SupportTeams, the imported plan (tasks, dependencies, imports),
the agent lease and the PAUSE FLAG (resume in the UI on purpose).

WHY the audit events are cleared although `events` is append-only (golden rule 4): a
rehearsal must start from an empty history (dashboards, forecast alerts and follow-ups read
it). The trigger is dropped and recreated inside the same transaction, and the full old
trail is in the backup taken first. Never run this on a real cutover.

Settings come from the environment only (.env is never opened); no mail or chat provider is
created, so nothing is sent and no mailbox is touched.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, delete, func, select, text, update
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import CLOCK_OFFSET_KEY
from cutover.config import Settings, get_settings
from cutover.db import (
    AppState,
    ChatPost,
    DashboardDigest,
    Event,
    Followup,
    Interpretation,
    MailboxCursor,
    Message,
    MockChat,
    MockChatMessage,
    Notification,
    Task,
    init_db,
    is_paused,
    make_engine,
    record_event,
    set_state,
    utcnow_naive,
)
from cutover.engine.forecast_alert import STATE_KEY as FORECAST_ALERT_KEY
from cutover.engine.plan_watch import remember_own_write
from cutover.engine.status import NOT_STARTED
from cutover.redact import safe_error
from cutover.tools.backup_db import backup, db_path_from_url

ACTOR = "reset_test_state"
FLAG = "--i-know-this-is-poc"
BACKUP_PREFIX = "reset-"
OK, FAILED, REFUSED = 0, 1, 2

# Children before parents (foreign keys). `events` is handled separately (trigger).
RUNTIME_TABLES = (Interpretation, Notification, Followup, Message, MockChatMessage, MockChat, ChatPost,
                  DashboardDigest, MailboxCursor)
# Same DDL as migration 0001 (applied revisions are never edited, so it is repeated here;
# tests/test_reset_test_state.py proves DELETE is blocked again afterwards).
_DROP_DELETE_TRIGGER = "DROP TRIGGER IF EXISTS events_no_delete"
_CREATE_DELETE_TRIGGER = ("CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events "
                          "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END")
# The only notes the agent writes into Comments (engine.handlers._note): "[2026-12-05 10:00 agent] ..."
_AGENT_NOTE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2} agent\] ")


def strip_agent_notes(comments: str | None) -> str | None:
    """Comments without the agent's note lines; the plan's own text is kept."""
    if not comments:
        return comments or None
    kept = [line for line in str(comments).split("\n") if not _AGENT_NOTE.match(line)]
    out = "\n".join(kept).strip()
    return out or None


@dataclass
class ResetReport:
    db_backup: Path | None = None
    plan_backup: Path | None = None
    deleted: dict[str, int] = field(default_factory=dict)
    tasks_reset: int = 0
    plan_rows_reset: int = 0
    paused: bool = False


def _refusal(settings: Settings, override: bool) -> str | None:
    if not override:
        if not settings.dry_run:
            return f"DRY_RUN is false; this is a test-only tool (add {FLAG} if this really is the PoC)"
        real = [f"{n}={v}" for n, v in (("MAIL_PROVIDER", settings.mail_provider),
                                         ("CHAT_PROVIDER", settings.chat_provider)) if v != "mock"]
        if real:
            return f"a real provider is configured ({', '.join(real)}); add {FLAG} if this really is the PoC"
    return None


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    ap = argparse.ArgumentParser(description="TEST-ONLY: reset runtime state and the plan statuses")
    ap.add_argument(FLAG, dest="poc", action="store_true",
                    help="allow running with DRY_RUN=false or a real mail/chat provider")
    ap.add_argument("--force", action="store_true", help="run even though an agent holds the lease")
    ap.add_argument("--dest", default="/data/backups", help="backup directory (default /data/backups)")
    args = ap.parse_args(argv)
    settings = settings or get_settings()

    refused = _refusal(settings, args.poc)
    if refused:
        print(f"REFUSED: {refused}")
        return REFUSED
    try:
        db_file = db_path_from_url(settings.database_url)
    except SystemExit as exc:
        print(f"REFUSED: {exc}")
        return REFUSED
    plan = Path(settings.plan_path)
    if not db_file.exists():
        print(f"REFUSED: database not found: {db_file}")
        return REFUSED
    if not plan.exists():
        print(f"REFUSED: plan file not found: {plan} (PLAN_PATH)")
        return REFUSED

    engine = make_engine(settings.database_url)
    try:
        init_db(engine)  # migrations are already at head normally; never drops anything
        if not args.force:
            from cutover.agent.lease import current_holder

            holder, _, alive = current_holder(engine)
            if alive:
                print(f"REFUSED: an agent is running ({holder}); stop it first (docker compose stop agent) "
                      "or add --force")
                return REFUSED
        return _reset(engine, db_file, plan, Path(args.dest))
    finally:
        engine.dispose()


def _reset(engine: Engine, db_file: Path, plan: Path, dest: Path) -> int:
    report = ResetReport()
    now = datetime.now(UTC)  # a CLI tool: real time names the backups (engine code uses Clock)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    try:
        report.db_backup = backup(db_file, dest, keep=0, now=now, prefix=BACKUP_PREFIX)
        report.plan_backup = dest / f"{BACKUP_PREFIX}{stamp}-{plan.name}"
        shutil.copy2(plan, report.plan_backup)
    except (OSError, SystemExit) as exc:
        print(f"FAILED before any change: backup could not be written ({safe_error(exc)})")
        return FAILED
    print(f"Backups: {report.db_backup}\n         {report.plan_backup}")

    _reset_db(engine, report)
    try:
        report.plan_rows_reset = ExcelPlanSource(plan).update_tasks(_plan_row_reset)
    except Exception as exc:  # noqa: BLE001 - the DB is already reset: say so and how to undo
        print(f"FAILED: the database was reset but the plan Excel was not ({safe_error(exc)}). "
              f"Close the file if it is open in Excel and run again, or restore {report.plan_backup}")
        return FAILED
    remember_own_write(engine, plan)  # our write: the plan watcher must not re-import it
    _print(report)
    return OK


def _reset_db(engine: Engine, report: ResetReport) -> None:
    with Session(engine) as s, s.begin():
        for model in RUNTIME_TABLES:
            report.deleted[model.__tablename__] = s.execute(delete(model)).rowcount or 0
        report.deleted["events"] = s.scalar(select(func.count()).select_from(Event)) or 0
        s.execute(text(_DROP_DELETE_TRIGGER))
        s.execute(delete(Event))
        s.execute(text(_CREATE_DELETE_TRIGGER))

        for task in s.scalars(select(Task)):
            task.comments = strip_agent_notes(task.comments)
        report.tasks_reset = s.execute(update(Task).values(
            status=NOT_STARTED, percent_complete=0.0, actual_start_utc=None, actual_end_utc=None,
            ready_notified_sim_utc=None, followup_episode=0, updated_utc=utcnow_naive())).rowcount or 0

        set_state(s, CLOCK_OFFSET_KEY, "0")
        s.execute(delete(AppState).where(AppState.key == FORECAST_ALERT_KEY))
        report.paused = is_paused(s)
        now = utcnow_naive()  # offset is 0 now: simulated time == real time
        record_event(s, actor=ACTOR, event_type="test_state_reset", sim_utc=now, entity_type="control",
                     entity_id="test_state",
                     after={"deleted": report.deleted, "tasks_reset": report.tasks_reset,
                            "db_backup": report.db_backup.name if report.db_backup else None,
                            "plan_backup": report.plan_backup.name if report.plan_backup else None},
                     reason="test-only reset (tools/reset_test_state); old audit trail is in the DB backup")


def _plan_row_reset(task_id: str, current: dict) -> dict:
    fields = {"status": NOT_STARTED, "percent_complete": 0}
    comments = current.get("comments")
    if isinstance(comments, str) and strip_agent_notes(comments) != (comments.strip() or None):
        fields["comments"] = strip_agent_notes(comments)  # only rows the agent annotated change
    return fields


def _print(r: ResetReport) -> None:
    print("Database reset (one transaction):")
    for table, n in r.deleted.items():
        print(f"  {table:<20} {n:>6} row(s) deleted")
    print(f"  tasks                {r.tasks_reset:>6} reset to {NOT_STARTED} (no % complete, actual dates, "
          "follow-ups or agent notes)")
    print("  clock offset         set to 0 (real time); forecast alert state cleared")
    print(f"Plan Excel: {r.plan_rows_reset} task row(s) reset to {NOT_STARTED}, % Complete 0, agent notes removed")
    print("Kept: migrations, People, SupportTeams, imported plan and dependencies, agent lease, pause flag")
    if r.paused:
        print("NOTE: the agent is PAUSED (unchanged); resume it in the UI when you are ready")
    print("Audit trail now starts with one 'test_state_reset' event; the old one is in the DB backup")
    print(json.dumps({"result": "reset", "deleted": r.deleted, "tasks_reset": r.tasks_reset,
                      "plan_rows_reset": r.plan_rows_reset}))


if __name__ == "__main__":
    sys.exit(main())
