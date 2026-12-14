"""Phase 11 test lab: test cycles, the engine side (deterministic, no UI, no provider).

start_new_cycle() is the database core of "Reset test", shared by the Test lab (the agent runs
it from a control request) and the offline CLI tools/reset_test_state. Backups, the plan Excel
and the safety refusals (mock providers + DRY_RUN only) wrap around it in later functions.

WHY cycles instead of deleting the old run: the audit trail stays append-only (golden rule 4)
and the previous rehearsal stays readable as "Old test". Every idempotency key includes the
cycle (migration 0008), so nothing from an old cycle can suppress a new cycle's email.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource, make_plan_source
from cutover.clock import CLOCK_OFFSET_KEY, Clock
from cutover.config import Settings
from cutover.db import (
    CYCLE_CURRENT,
    CYCLE_DELETED,
    CYCLE_OLD,
    AppState,
    ChatPost,
    ChatReply,
    ControlRequest,
    DashboardDigest,
    Followup,
    Interpretation,
    Message,
    MockChat,
    MockChatMessage,
    Notification,
    Task,
    TestCycle,
    current_cycle_id,
    is_paused,
    record_event,
    set_state,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine.plan_location import refuse_if_sharepoint
from cutover.engine.control_requests import (
    DELETE_OLD_CYCLES,
    MAX_PAYLOAD_BYTES,
    RELOAD_PLAN,
    RESET_TEST,
    SET_CUTOVER_START,
    Handler,
    Refused,
)
from cutover.engine.cutover_start import effective_cutover_start, set_cutover_start
from cutover.engine.forecast_alert import STATE_KEY as FORECAST_ALERT_KEY
from cutover.engine.plan_import import ImportReport
from cutover.engine.plan_store import run_import, validate_plan
from cutover.engine.plan_watch import remember_own_write
from cutover.engine.status import NOT_STARTED
from cutover.redact import safe_error
from cutover.tools.backup_db import backup, db_path_from_url

RESET_CONFIRM = "RESET"  # the word typed in the Test lab; the agent checks it again
BACKUP_PREFIX = "reset-"
RELOAD_CONFIRM = "RELOAD"
RELOAD_PREFIX = "reload-"
START_CONFIRM = "START"
MAX_START_MINUTES = 7 * 24 * 60  # "now + N minutes": at most a week ahead
SHIFT_PREFIX = "shift-"
# "now + N" moves a little between the preview and the agent's tick; anything more means the
# plan or the start changed since the preview, and the shift is refused.
SHIFT_TOLERANCE_SECONDS = 5 * 60
KEEP, RESET = "keep", "reset"  # reload: keep the DB statuses, or reset them (new test cycle)
_XLSX_MAGIC = b"PK\x03\x04"  # .xlsx is a zip file

# The only notes the agent writes into Comments (engine.handlers._note): "[2026-12-05 10:00 agent] ..."
_AGENT_NOTE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2} agent\] ")

# Control-request handlers the agent runs (engine.control_requests). Each Test lab action
# (reset, reload plan, cutover start, delete old tests) registers itself here in its own
# edit; until then the agent refuses that kind ("not available in this agent version").
HANDLERS: dict[str, Handler] = {}


def strip_agent_notes(comments: str | None) -> str | None:
    """Comments without the agent's note lines; the plan's own text is kept."""
    if not comments:
        return comments or None
    kept = [line for line in str(comments).split("\n") if not _AGENT_NOTE.match(line)]
    out = "\n".join(kept).strip()
    return out or None


def start_new_cycle(s: Session, *, actor: str, sim_utc: datetime, label: str | None = None,
                    details: dict | None = None) -> TestCycle:
    """Archive the current cycle as 'old' and open a new current one, in the caller's transaction.

    Also resets every task to Not Started (no % complete, actual dates, ready-notified time or
    agent notes; follow-up episode 0), sets the clock offset to 0 and clears the forecast alert
    state. Kept: People, support teams, plan fields incl. planned dates, dependencies, the pause
    flag and ALL audit events. One 'test_cycle_started' event marks where the new cycle's part
    of the audit trail begins (first_event_id). sim_utc: pass real time, since the offset becomes 0.
    details (e.g. backup file names) are added to that one event.
    """
    now = utcnow_naive()
    old = s.get(TestCycle, current_cycle_id(s))
    old.state, old.ended_real_utc = CYCLE_OLD, now
    new = TestCycle(state=CYCLE_CURRENT, label=label, started_real_utc=now, started_by=actor)
    s.add(new)
    s.flush()

    for task in s.scalars(select(Task)):
        task.comments = strip_agent_notes(task.comments)
    tasks_reset = s.execute(update(Task).values(
        status=NOT_STARTED, percent_complete=0.0, actual_start_utc=None, actual_end_utc=None,
        ready_notified_sim_utc=None, followup_episode=0, auto_completed_sim_utc=None,
        updated_utc=now)).rowcount or 0

    set_state(s, CLOCK_OFFSET_KEY, "0")
    s.execute(delete(AppState).where(AppState.key == FORECAST_ALERT_KEY))
    ev = record_event(s, actor=actor, event_type="test_cycle_started", sim_utc=sim_utc, entity_type="test_cycle",
                      entity_id=str(new.id), before={"cycle": old.id},
                      after={"cycle": new.id, "tasks_reset": tasks_reset, **(details or {})},
                      reason=f"new test cycle {new.id}; cycle {old.id} kept as an old test")
    s.flush()
    new.first_event_id = ev.id
    return new


# --- Reset test: shared by the agent (Test lab request) and the offline CLI ----------------------


class ResetFailed(Exception):
    """Reset stopped part-way; the message says what changed and which backup restores it."""


@dataclass
class ResetReport:
    old_cycle: int
    new_cycle: int
    tasks_reset: int
    plan_rows_reset: int
    db_backup: str
    plan_backup: str
    paused: bool


def reset_refusal(settings: Settings) -> str | None:
    """The reset safety rules, for the Test lab and the CLI alike, with NO override: mock mail AND
    mock chat AND DRY_RUN=true, a SQLite file database and an existing plan file. None = allowed.
    v0.26: never under a SharePoint source (a controlled plan is never reset, replaced or shifted)."""
    sharepoint = refuse_if_sharepoint(settings)
    if sharepoint:
        return sharepoint
    real = [f"{n}={v}" for n, v in (("MAIL_PROVIDER", settings.mail_provider),
                                     ("CHAT_PROVIDER", settings.chat_provider)) if v != "mock"]
    if real:
        return f"a real provider is configured ({', '.join(real)}); Reset test runs only with mock mail and chat"
    if not settings.dry_run:
        return "DRY_RUN is false; Reset test runs only with DRY_RUN=true"
    try:
        db_file = db_path_from_url(settings.database_url)
    except SystemExit as exc:  # backup_db signals with SystemExit; never let it reach the agent
        return str(exc)
    if not db_file.exists():
        return f"database not found: {db_file}"
    if not Path(settings.plan_path).exists():
        return f"plan file not found: {settings.plan_path} (PLAN_PATH)"
    return None


def default_backup_dir(settings: Settings) -> Path:
    """The backups folder next to the database (/data/backups in the containers)."""
    return db_path_from_url(settings.database_url).parent / "backups"


def reset_test(engine: Engine, settings: Settings, *, actor: str, dest: Path | None = None) -> ResetReport:
    """Back up, then start a new test cycle and reset statuses in the DB and the plan Excel.

    1. refusal -> Refused (nothing touched, no backup);
    2. backups of the DB (online, integrity-checked) and the plan Excel -> dest/reset-<UTC>.*;
       a failure is ResetFailed, never SystemExit (that would stop the agent);
    3. ONE transaction: start_new_cycle (old cycle kept as an old test, tasks Not Started, offset 0,
       forecast alert cleared; audit events only gain one 'test_cycle_started' naming the backups);
    4. the plan Excel: Status Not Started, % Complete 0, agent notes removed (planned dates kept),
       then remember_own_write so the plan watcher does not re-import our own change.
    """
    refused = reset_refusal(settings)
    if refused:
        raise Refused(refused)
    db_file, plan = db_path_from_url(settings.database_url), Path(settings.plan_path)
    dest = dest or default_backup_dir(settings)
    now = utcnow_naive().replace(tzinfo=UTC)  # names the backups (bookkeeping, not engine logic)
    try:
        db_backup = backup(db_file, dest, keep=0, now=now, prefix=BACKUP_PREFIX)
        plan_backup = dest / f"{BACKUP_PREFIX}{now.strftime('%Y%m%dT%H%M%SZ')}-{plan.name}"
        shutil.copy2(plan, plan_backup)
    except (OSError, SystemExit) as exc:
        raise ResetFailed(f"nothing changed: the backup could not be written ({safe_error(exc)})") from None

    with Session(engine) as s, s.begin():
        old = current_cycle_id(s)
        new = start_new_cycle(s, actor=actor, sim_utc=utcnow_naive(),  # offset is 0 now: sim == real
                              details={"db_backup": db_backup.name, "plan_backup": plan_backup.name})
        new_id = new.id
        tasks_reset = s.scalar(select(func.count()).select_from(Task)) or 0
        paused = is_paused(s)
    try:
        rows = ExcelPlanSource(plan).update_tasks(_plan_row_reset)
    except Exception as exc:  # noqa: BLE001 - the DB is already reset: say so and how to undo
        raise ResetFailed(f"database was reset but the plan Excel was not; restore {plan_backup.name} or close "
                          f"the file and run again ({safe_error(exc)})") from None
    remember_own_write(engine, plan)
    return ResetReport(old_cycle=old, new_cycle=new_id, tasks_reset=tasks_reset, plan_rows_reset=rows,
                       db_backup=db_backup.name, plan_backup=plan_backup.name, paused=paused)


def _plan_row_reset(task_id: str, current: dict) -> dict:
    fields = {"status": NOT_STARTED, "percent_complete": 0}
    comments = current.get("comments")
    if isinstance(comments, str) and strip_agent_notes(comments) != (comments.strip() or None):
        fields["comments"] = strip_agent_notes(comments)  # only rows the agent annotated change
    return fields


def _handle_reset(engine: Engine, settings: Settings, clock: Clock, req: ControlRequest) -> dict:
    """Agent side of the Test lab's Reset test: the typed confirmation is checked again here."""
    params = json.loads(req.params_json or "{}")
    if not isinstance(params, dict) or params.get("confirm") != RESET_CONFIRM:
        raise Refused(f"confirmation missing: type {RESET_CONFIRM} to reset")
    return asdict(reset_test(engine, settings, actor=f"agent (requested by {req.requested_by})"))


HANDLERS[RESET_TEST] = _handle_reset


# --- Reload plan data: re-import mid-run, optionally from an uploaded .xlsx ----------------------


class ReloadFailed(Exception):
    """Reload stopped part-way; the message says what is in force now."""


def check_upload(name: str | None, data: bytes) -> str | None:
    """Cheap checks before an upload is parsed. None = acceptable.
    WHY .xlsx only: .xlsm carries macros; the agent never needs them and never runs them."""
    if not name or not name.lower().endswith(".xlsx"):
        return "only .xlsx files are accepted (.xlsm and other formats are refused)"
    if len(data) > MAX_PAYLOAD_BYTES:
        return f"upload too large ({len(data):,} bytes; max {MAX_PAYLOAD_BYTES:,})"
    if not data.startswith(_XLSX_MAGIC):
        return "the file is not an Excel workbook"
    return None


def validate_upload(name: str | None, data: bytes, settings: Settings) -> ImportReport:
    """Validate an uploaded plan READ-ONLY from a private temporary copy (Test lab preview and the
    agent alike): no database access, PLAN_PATH untouched. ValueError for a refused upload."""
    problem = check_upload(name, data)
    if problem:
        raise ValueError(problem)
    with tempfile.TemporaryDirectory(prefix="cutover-upload-") as d:
        path = Path(d) / "upload.xlsx"
        path.write_bytes(data)
        return validate_plan(make_plan_source(settings, path), settings)


def reload_plan(engine: Engine, settings: Settings, clock: Clock, *, actor: str, statuses: str,
                upload: tuple[str | None, bytes] | None = None) -> dict:
    """Re-import the plan now; with an upload, replace PLAN_PATH first (after validation and a backup).

    keep:  a normal import (plan-owned fields refresh, the DB keeps statuses), like the Plan page.
    reset: the import, then reset_test() (its refusals, backups and a new test cycle).
    Uploading or resetting is test mode only (reset_refusal: mock mail + chat, DRY_RUN=true);
    re-importing the current file with keep is allowed in any mode, as on the Plan page.
    A refused or failed reload leaves PLAN_PATH as it was.
    """
    if statuses not in (KEEP, RESET):
        raise Refused(f"statuses must be '{KEEP}' or '{RESET}'")
    sharepoint = refuse_if_sharepoint(settings)  # v0.26: also the plain re-import of the current file
    if sharepoint:
        raise Refused(sharepoint)
    if upload is not None or statuses == RESET:
        refused = reset_refusal(settings)
        if refused:
            raise Refused(f"uploading a plan or resetting statuses is test-mode only: {refused}")
    plan = Path(settings.plan_path)
    if not plan.exists():
        raise Refused(f"plan file not found: {settings.plan_path} (PLAN_PATH)")
    result: dict = {"source": "upload" if upload is not None else "current", "statuses": statuses}

    backup_path: Path | None = None
    if upload is not None:
        name, data = upload
        try:
            report = validate_upload(name, data, settings)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - unreadable workbook
            raise Refused(f"the upload could not be read ({safe_error(exc)})") from None
        if not report.ok:
            raise Refused(f"the upload failed validation: {report.fatal}")
        dest = default_backup_dir(settings)
        backup_path = dest / f"{RELOAD_PREFIX}{utcnow_naive().strftime('%Y%m%dT%H%M%SZ')}-{plan.name}"
        try:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(plan, backup_path)
            _atomic_write(plan, data)
        except OSError as exc:
            raise ReloadFailed(f"nothing changed: the plan could not be backed up or replaced "
                               f"({safe_error(exc)})") from None
        result.update(upload=name, plan_backup=backup_path.name)

    report = run_import(engine, make_plan_source(settings, plan), settings, clock, actor=actor)
    if not report.ok:
        if backup_path is not None:  # validated, yet failed: put the previous plan back
            _atomic_write(plan, backup_path.read_bytes())
        remember_own_write(engine, plan)
        raise ReloadFailed(f"import failed, the previous plan stays in force: {report.fatal}")
    remember_own_write(engine, plan)  # our own write / import: the plan watcher must not re-import it
    result["import"] = {k: report.counts.get(k, 0) for k in ("tasks", "errors", "warnings", "quarantined")}
    if statuses == RESET:
        result["reset"] = asdict(reset_test(engine, settings, actor=actor))
    return result


def _atomic_write(path: Path, data: bytes) -> None:
    """Temp file next to the plan, then rename over it: readers see the old or the new file, never half."""
    fd, tmp = tempfile.mkstemp(prefix=".~plan-", suffix=".xlsx", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _handle_reload(engine: Engine, settings: Settings, clock: Clock, req: ControlRequest) -> dict:
    """Agent side of the Test lab's Reload plan data: confirmation and parameters checked again."""
    params = json.loads(req.params_json or "{}")
    if not isinstance(params, dict) or params.get("confirm") != RELOAD_CONFIRM:
        raise Refused(f"confirmation missing: type {RELOAD_CONFIRM} to reload")
    source = params.get("source")
    if source not in ("current", "upload"):
        raise Refused("source must be 'current' or 'upload'")
    upload = None
    if source == "upload":
        if req.payload is None:
            raise Refused("no file was uploaded")
        upload = (req.payload_name, req.payload)
    return reload_plan(engine, settings, clock, actor=f"agent (requested by {req.requested_by})",
                       statuses=params.get("statuses"), upload=upload)


HANDLERS[RELOAD_PLAN] = _handle_reload


# --- Cutover start time: a runtime setting that overrides CUTOVER_START ------------------------------


def _handle_cutover_start(engine: Engine, settings: Settings, clock: Clock, req: ControlRequest) -> dict:
    """Agent side of the Test lab's Cutover start time.

    mode 'at' (ISO time WITH its offset, from the picker), 'now_plus' (minutes after the SIMULATED
    now, computed here when the agent runs it) or 'clear' (back to CUTOVER_START). Allowed in any
    mode: it changes when tasks count as overdue and, with RELEASE_GATE_CUTOVER_START on, when tasks are
    first released (never WHO may be emailed: every send rule still applies).
    """
    params = json.loads(req.params_json or "{}")
    if not isinstance(params, dict) or params.get("confirm") != START_CONFIRM:
        raise Refused(f"confirmation missing: type {START_CONFIRM} to change the cutover start")
    mode = params.get("mode")
    if mode == "at":
        try:
            value = datetime.fromisoformat(str(params.get("at")))
        except ValueError:
            raise Refused("'at' is not a valid date and time") from None
        if value.tzinfo is None:
            raise Refused("'at' needs a timezone offset")
    elif mode == "now_plus":
        minutes = params.get("minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= MAX_START_MINUTES:
            raise Refused(f"minutes must be a whole number from 0 to {MAX_START_MINUTES}")
        value = clock.now() + timedelta(minutes=minutes)
    elif mode == "clear":
        value = None
    else:
        raise Refused("mode must be 'at', 'now_plus' or 'clear'")
    actor = f"agent (requested by {req.requested_by})"
    shift = None
    if params.get("shift_dates") is True:  # default off: only an explicit true shifts the plan
        sharepoint = refuse_if_sharepoint(settings)  # v0.26: setting the start alone stays allowed
        if sharepoint:
            raise Refused(sharepoint)
        target = value if value is not None else settings.cutover_start_at
        shift = _shift_planned_dates(engine, settings, clock, target, params.get("preview"), actor=actor)
    with Session(engine) as s, s.begin():
        before, after = set_cutover_start(s, settings, value, actor=actor, sim_utc=to_naive_utc(clock.now()),
                                          reason=f"Test lab: cutover start {mode}"
                                          + (f"; planned dates shifted ({shift['shifted_tasks']} task rows)"
                                             if shift else ""),
                                          details={"shift": shift} if shift else None)
    result = {"mode": mode, "before": before[0], "before_source": before[1], "after": after[0],
              "after_source": after[1]}
    if shift:
        result["shift"] = shift
    return result


@dataclass(frozen=True)
class ShiftPreview:
    possible: bool
    why_not: str | None
    delta: timedelta | None  # new start - current effective start, in whole minutes
    dated_tasks: int  # non-removed tasks with a planned start or end


def shift_preview(s: Session, settings: Settings, new_start: datetime | None) -> ShiftPreview:
    """Read-only: what 'shift all planned dates by the same change' would do (Test lab preview and
    the agent's re-check). The delta is rounded to whole minutes so shifted times stay on minutes."""
    current = effective_cutover_start(s, settings)[0]
    if current is None:
        return ShiftPreview(False, "there is no current cutover start to measure the change from", None, 0)
    if new_start is None:
        return ShiftPreview(False, "the new cutover start is empty (CUTOVER_START is not set)", None, 0)
    delta = timedelta(minutes=round((new_start - current).total_seconds() / 60))
    dated = s.scalar(select(func.count()).select_from(Task).where(
        Task.removed.is_(False),
        (Task.planned_start_utc.is_not(None)) | (Task.planned_end_utc.is_not(None)))) or 0
    if dated == 0:
        return ShiftPreview(False, "no task in the plan has planned dates (the cutover start alone moves it)",
                            delta, 0)
    return ShiftPreview(True, None, delta, dated)


def _shift_planned_dates(engine: Engine, settings: Settings, clock: Clock, target: datetime | None,
                         preview: object, *, actor: str) -> dict:
    """Test mode only. Re-check the preview, back up the plan, shift its date cells, re-import."""
    refused = reset_refusal(settings)
    if refused:
        raise Refused(f"shifting planned dates is test-mode only: {refused}")
    with Session(engine) as s:
        pv = shift_preview(s, settings, target)
    if not pv.possible:
        raise Refused(pv.why_not)
    try:
        expected_delta = int(preview["delta_seconds"])  # type: ignore[index]
        expected_tasks = int(preview["tasks"])  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        raise Refused("the preview is missing; preview the shift first") from None
    if expected_tasks != pv.dated_tasks or abs(expected_delta - pv.delta.total_seconds()) > SHIFT_TOLERANCE_SECONDS:
        raise Refused("the plan or the start changed since the preview; preview again")

    plan = Path(settings.plan_path)
    dest = default_backup_dir(settings)
    backup_path = dest / f"{SHIFT_PREFIX}{utcnow_naive().strftime('%Y%m%dT%H%M%SZ')}-{plan.name}"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(plan, backup_path)
    except OSError as exc:
        raise ReloadFailed(f"nothing changed: the plan could not be backed up ({safe_error(exc)})") from None
    try:
        res = ExcelPlanSource(plan).shift_dates(pv.delta, settings.tz)
    except Exception as exc:  # noqa: BLE001 - the save is atomic: the plan is unchanged
        raise ReloadFailed(f"nothing changed: the planned dates could not be shifted ({safe_error(exc)})") from None
    report = run_import(engine, make_plan_source(settings, plan), settings, clock, actor=actor)
    if not report.ok:
        _atomic_write(plan, backup_path.read_bytes())
        remember_own_write(engine, plan)
        raise ReloadFailed(f"import failed after the shift; the previous plan was restored: {report.fatal}")
    remember_own_write(engine, plan)  # our own write: the plan watcher must not re-import it
    return {"shifted_tasks": res.rows_shifted, "delta_seconds": int(pv.delta.total_seconds()),
            "skipped": res.skipped, "plan_backup": backup_path.name}


HANDLERS[SET_CUTOVER_START] = _handle_cutover_start


# --- Delete old tests: permanently remove the simulated data of OLD cycles --------------------------

DELETE_CONFIRM = "DELETE"
# Children before parents (mock_chat_messages -> mock_chats). Everything a cycle simulated.
_CYCLE_DATA = (MockChatMessage, MockChat, ChatPost, ChatReply, Interpretation, Notification, Followup, DashboardDigest,
               Message)


def delete_refusal(settings: Settings) -> str | None:
    """Only with mock mail AND mock chat: this deletes local simulated data, never a mailbox."""
    real = [f"{n}={v}" for n, v in (("MAIL_PROVIDER", settings.mail_provider),
                                     ("CHAT_PROVIDER", settings.chat_provider)) if v != "mock"]
    if real:
        return f"a real provider is configured ({', '.join(real)}); old tests can be deleted only with mock providers"
    return None


def delete_old_cycles(engine: Engine, settings: Settings, *, cycles: list[int] | str, actor: str,
                      sim_utc: datetime) -> dict:
    """Permanently delete the simulated data of OLD test cycles (cycles = [ids] or "all"), in ONE transaction.

    Deleted per cycle: messages, notifications, interpretations, follow-ups, chat posts, mock chats and
    their messages, digest rows. NEVER deleted: audit events (one 'test_cycles_deleted' event is ADDED
    with the counts), tasks, People, the plan. The cycle row stays, marked 'deleted', so the audit
    trail can still name it. A cycle holding any record of a real send is refused and kept whole.
    No provider is created: no mailbox is ever touched.
    """
    refused = delete_refusal(settings)
    if refused:
        raise Refused(refused)
    with Session(engine) as s, s.begin():
        current = current_cycle_id(s)
        if cycles == "all":
            ids = list(s.scalars(select(TestCycle.id).where(TestCycle.state == CYCLE_OLD).order_by(TestCycle.id)))
            if not ids:
                raise Refused("there are no old tests to delete")
        elif isinstance(cycles, list) and cycles and all(isinstance(c, int) and not isinstance(c, bool)
                                                         for c in cycles):
            ids = sorted(set(cycles))
        else:
            raise Refused("cycles must be a list of cycle numbers or 'all'")
        for cid in ids:
            row = s.get(TestCycle, cid)
            if row is None:
                raise Refused(f"test cycle {cid} does not exist")
            if cid == current or row.state == CYCLE_CURRENT:
                raise Refused(f"test cycle {cid} is the test in progress; it cannot be deleted")
            if row.state == CYCLE_DELETED:
                raise Refused(f"test cycle {cid} was already deleted")
            real = _real_provider(s, cid)
            if real:
                raise Refused(f"test cycle {cid} contains records of real sends ({real}); it is kept")

        counts = {m.__tablename__: 0 for m in _CYCLE_DATA}
        per_cycle: dict[int, dict[str, int]] = {}
        now = utcnow_naive()
        for cid in ids:
            mine = {m.__tablename__: s.execute(delete(m).where(m.cycle_id == cid)).rowcount or 0 for m in _CYCLE_DATA}
            per_cycle[cid] = mine
            for k, v in mine.items():
                counts[k] += v
            row = s.get(TestCycle, cid)
            row.state, row.deleted_real_utc, row.deleted_counts_json = CYCLE_DELETED, now, json.dumps(mine)
        record_event(s, actor=actor, event_type="test_cycles_deleted", sim_utc=sim_utc, entity_type="test_cycle",
                     entity_id=",".join(str(c) for c in ids), after={"cycles": ids, "deleted": counts},
                     reason=f"old test data deleted permanently (cycles {', '.join(map(str, ids))}); "
                            "audit events kept")
    return {"cycles": ids, "deleted": counts, "per_cycle": per_cycle}


def _real_provider(s: Session, cid: int) -> str | None:
    """The first non-mock provider found in a cycle's records, or None (all simulated)."""
    for model in (Message, Notification, ChatPost, ChatReply):
        found = s.scalar(select(model.provider).where(model.cycle_id == cid, model.provider.is_not(None),
                                                      model.provider != "mock").limit(1))
        if found:
            return f"{model.__tablename__} via {found}"
    return None


def _handle_delete(engine: Engine, settings: Settings, clock: Clock, req: ControlRequest) -> dict:
    """Agent side of 'Delete' / 'Delete all old tests': confirmation and cycles checked again."""
    params = json.loads(req.params_json or "{}")
    if not isinstance(params, dict) or params.get("confirm") != DELETE_CONFIRM:
        raise Refused(f"confirmation missing: type {DELETE_CONFIRM} to delete old tests")
    return delete_old_cycles(engine, settings, cycles=params.get("cycles"),
                             actor=f"agent (requested by {req.requested_by})", sim_utc=to_naive_utc(clock.now()))


HANDLERS[DELETE_OLD_CYCLES] = _handle_delete


# --- read-only: the cycles the Simulated Inbox / Teams pages group by -------------------------------


@dataclass(frozen=True)
class CycleInfo:
    id: int
    state: str
    started_utc: datetime
    ended_utc: datetime | None


def list_cycles(s: Session) -> tuple[CycleInfo, list[CycleInfo], int]:
    """(the test in progress, the old tests newest first, how many old tests were deleted)."""
    rows = list(s.scalars(select(TestCycle).order_by(TestCycle.id.desc())))
    info = [CycleInfo(r.id, r.state, r.started_real_utc, r.ended_real_utc) for r in rows]
    current = next(c for c in info if c.id == current_cycle_id(s))
    return current, [c for c in info if c.state == CYCLE_OLD], sum(c.state == CYCLE_DELETED for c in info)


# v0.28: the production schedule shift runs through the same agent queue; its handler lives in its own module
# (Cutover Manager, Production Cutover page) and only registers here, so main.py keeps one handler map.
from cutover.engine.schedule_shift import cr_handlers as _schedule_handlers  # noqa: E402

HANDLERS.update(_schedule_handlers)
