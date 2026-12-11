"""SharePoint write-back (v0.26, Client Configurability 1c), with guard rails.

WHY one batched step in the agent: under a SharePoint source every per-event writer (reply handlers, summaries,
the Readiness override, the simulated Inbox / Teams pages) gets plan_source=None (engine/plan_location.
plan_writer), so nothing but this step ever calls Graph to write: one writer, one token, one eTag per tick.

What it does (only when the source is SharePoint AND plan.writeback_enabled is "true"; default off):
1. desired cells = Status / % Complete / Comments of every non-removed task in the DATABASE (the source of
   truth); a digest of them. Same digest as the last successful write -> nothing to do, no Graph call.
2. download the current file, locate the cells (adapters.plan_excel.locate_task_cells: the same rules as the
   local write-back), and write ONLY the cells whose value differs. Never another cell, never a blind replace.
3. the write is conditional on the eTag of the file just read (PLAN_WRITEBACK_MODE: "range" = Excel range
   update through Graph, the default; "upload" = edit a temp copy and conditional upload, the fallback).
   Text that would start a formula (= + - @) is written as literal text.
4. 412 (someone saved in between): re-read once; if cells still need writing, write once more; otherwise, or on a
   second 412, skip and audit plan_writeback_conflict. The database is never changed by this step.
5. success: audit plan_written_back and record the new version as the agent's OWN write, so the plan watcher
   does not re-import it. It is "clean" only when the file we wrote into was the version last imported or
   written by us; otherwise somebody's change is inside it and the watcher imports it as an external change.

External changes (detected by the plan watcher, recorded here): any new version that is neither the last
imported one nor our own clean write -> imported as today + plan_changed_externally (old / new eTag, last
modified, modified-by display name as DATA) + a warning on the Admin page and the Status line that stays until
the Cutover Manager acknowledges it (audited). "In progress" (stronger warning) = any non-removed task not Not
Started, or the effective cutover start has passed.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime

import openpyxl
from openpyxl.utils import get_column_letter
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from cutover.adapters.graph_client import CellWrite, GraphError, ItemMeta
from cutover.adapters.plan_excel import TaskCells, locate_task_cells
from cutover.adapters.plan_fetch import PlanSourceError, SharePointFetcher
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import Task, get_state, record_event, set_state, to_naive_utc, utcnow_naive
from cutover.engine.cm_access import CutoverManagerActor, require_cutover_manager
from cutover.engine.client_settings import PLAN_WRITEBACK_ENABLED, SettingError, get_value, set_plan_value
from cutover.engine.plan_location import is_sharepoint, make_plan_fetcher
from cutover.engine.status import NOT_STARTED
from cutover.redact import safe_error

log = logging.getLogger("cutover.plan_writeback")
ACTOR = "agent:plan_writeback"
ENABLE_WORD = "ENABLE WRITEBACK"
STATE_KEY = "plan_writeback_state"  # {"digest", "error", "at"}
OWN_KEY = "plan_own_write"  # {"version", "etag", "app_id", "clean", "at"}
EXTERNAL_KEY = "plan_external_change"  # the warning; see record_external_change
FORMULA_START = ("=", "+", "-", "@")
KEYS = ("status", "percent_complete", "comments")


# --- the switch (Admin) ------------------------------------------------------------------------------------


def writeback_enabled(s: Session, settings: Settings) -> bool:
    return get_value(s, settings, PLAN_WRITEBACK_ENABLED) == "true"


def set_writeback(s: Session, cm: CutoverManagerActor, settings: Settings, enabled: bool, *,
                  confirm: str | None = None) -> bool:
    """Turn SharePoint write-back on (typed ENABLE WRITEBACK) or off (caller commits). Audited."""
    require_cutover_manager(cm, settings)
    if enabled and (confirm or "").strip() != ENABLE_WORD:
        raise SettingError(f"type {ENABLE_WORD} to let the agent write Status, % Complete and Comments to SharePoint")
    set_plan_value(s, cm, settings, PLAN_WRITEBACK_ENABLED, "true" if enabled else "false")
    return enabled


# --- what to write -------------------------------------------------------------------------------------------


def desired_cells(s: Session) -> dict[str, dict]:
    """The database view of the agent-owned cells, exactly the fields plan_sync writes for a local plan."""
    out = {}
    for t in s.scalars(select(Task).where(Task.removed.is_(False)).order_by(Task.task_id)):
        fields = {"status": t.status, "comments": t.comments}
        if t.percent_complete is not None:
            fields["percent_complete"] = t.percent_complete
        out[t.task_id] = fields
    return out


def digest(desired: dict[str, dict]) -> str:
    return hashlib.sha256(json.dumps(desired, sort_keys=True, default=str).encode()).hexdigest()


def _same(key: str, current, wanted) -> bool:  # noqa: ANN001
    """Does the cell already say what the database says, as the IMPORTER reads it? (A blank Status cell imports
    as Not Started, '40%' as 40, a stripped text as itself.) Only real differences are ever written."""
    from cutover.engine.plan_import import parse_percent
    from cutover.engine.status import canonical

    if isinstance(current, str):
        current = current[1:] if current.startswith("'") else current  # a literal-text prefix reads back either way
        current = current.strip() or None
    if key == "status":
        return (canonical(current) or (NOT_STARTED if current is None else None)) == (canonical(wanted) or wanted)
    if key == "percent_complete":
        if current is None or wanted is None:
            return current is None and wanted is None
        try:
            if float(current) == float(wanted):
                return True
            return parse_percent(current) == float(wanted)
        except (TypeError, ValueError):
            return False
    wanted = wanted.strip() or None if isinstance(wanted, str) else wanted
    return current == wanted


@dataclass(frozen=True)
class Change:
    task_id: str
    key: str
    sheet: str
    address: str
    value: object


def compute_changes(cells: TaskCells, desired: dict[str, dict]) -> list[Change]:
    """Only cells that exist in the plan (row and column) and differ from the database."""
    out = []
    for tid, fields in desired.items():
        row = cells.rows.get(tid)
        if row is None:
            continue  # not in this version of the plan: never add rows
        for key in KEYS:
            if key not in cells.cols:
                continue  # the plan has no such column: never add columns
            wanted = fields.get(key)
            if key == "percent_complete" and key not in fields:
                continue
            if not _same(key, cells.values.get(tid, {}).get(key), wanted):
                out.append(Change(tid, key, cells.sheet, f"{get_column_letter(cells.cols[key])}{row}", wanted))
    return out


def literal(value):  # noqa: ANN001, ANN201
    """Text the workbook would read as a formula is sent with Excel's literal-text prefix."""
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


# --- the write mechanism (switchable: PLAN_WRITEBACK_MODE) ---------------------------------------------------


class ScheduleGuardError(ValueError):
    """v0.28: a write would touch the workbook beyond what the operation may change; nothing was sent."""


def only_status_cells(changes: list[Change]) -> None:
    """The status write-back writes Status, % Complete and Comments ONLY (never a date): checked before any call."""
    bad = sorted({c.key for c in changes if c.key not in KEYS})
    if bad:
        raise ScheduleGuardError(f"the status write-back may not write {', '.join(bad)}")


class PlanCellWriter:
    mode = "?"

    def write(self, fetcher: SharePointFetcher, data: bytes, changes: list[Change], if_match: str) -> ItemMeta:
        raise NotImplementedError

    def write_schedule(self, fetcher: SharePointFetcher, original: bytes, shifted: bytes, if_match: str) -> ItemMeta:
        """v0.28 schedule shift: ONE conditional upload (all or nothing), whatever PLAN_WRITEBACK_MODE says (the range
        API writes cell by cell and could stop half-way). May change ONLY the four date/time columns of Task-ID rows
        and no workbook feature (plan_excel.schedule_guard), checked before anything is sent."""
        from cutover.adapters.plan_excel import schedule_guard, upload_unsafe_parts

        parts = upload_unsafe_parts(original)
        if parts:
            raise ScheduleGuardError("the plan contains " + ", ".join(parts) + ", which an upload would drop")
        problems = schedule_guard(original, shifted)
        if problems:
            raise ScheduleGuardError("; ".join(problems))
        return fetcher.write(lambda client, ref: client.upload(ref, shifted, if_match))


class RangeWriter(PlanCellWriter):
    """Excel range update through Graph: only the changed cells are touched; the workbook stays as it is.
    UNVERIFIED with a real tenant: app-only workbook API under Sites.Selected (docs/CLIENT_IT_SETUP.md)."""

    mode = "range"

    def write(self, fetcher, data, changes, if_match):  # noqa: ANN001, ANN201
        only_status_cells(changes)  # v0.28: never a date, whatever the caller passes
        cells = [CellWrite(c.sheet, c.address, literal(c.value)) for c in changes]
        return fetcher.write(lambda client, ref: client.update_cells(ref, cells, if_match))


class UploadWriter(PlanCellWriter):
    """Fallback: edit the downloaded copy (only the changed cells, as literal text) and upload it with If-Match.
    Re-saves the workbook through openpyxl, which may drop charts, images, data validation or conditional
    formatting; that is why "range" is the default."""

    mode = "upload"

    def write(self, fetcher, data, changes, if_match):  # noqa: ANN001, ANN201
        only_status_cells(changes)  # v0.28: never a date, whatever the caller passes
        wb = openpyxl.load_workbook(io.BytesIO(data))  # not data_only: formulas elsewhere stay formulas
        try:
            for c in changes:
                cell = wb[c.sheet][c.address]
                cell.value = c.value
                if isinstance(c.value, str):
                    cell.data_type = "s"  # literal text, never a formula
            out = io.BytesIO()
            wb.save(out)
        finally:
            wb.close()
        body = out.getvalue()
        return fetcher.write(lambda client, ref: client.upload(ref, body, if_match))


WRITERS: dict[str, type[PlanCellWriter]] = {"range": RangeWriter, "upload": UploadWriter}


# --- the agent step --------------------------------------------------------------------------------------------


@dataclass
class WritebackResult:
    state: str  # disabled | not_imported | unchanged | written | conflict | failed
    cells: int = 0
    tasks: list[str] = field(default_factory=list)
    error: str | None = None


def _json_state(s: Session, key: str) -> dict:
    try:
        data = json.loads(get_state(s, key) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def run_writeback(engine: Engine, settings: Settings, clock: Clock, *,
                  fetcher: SharePointFetcher | None = None) -> WritebackResult | None:
    """The agent's plan_writeback step. None when the plan is not on SharePoint."""
    if not is_sharepoint(settings):
        return None
    from cutover.engine.plan_watch import STATE_KEY as SEEN_KEY  # local: plan_watch imports this module

    with Session(engine) as s:
        if not writeback_enabled(s, settings):
            return WritebackResult("disabled")
        desired = desired_cells(s)
        seen, own, state = _json_state(s, SEEN_KEY), _json_state(s, OWN_KEY), _json_state(s, STATE_KEY)
        fetcher = fetcher or make_plan_fetcher(settings, s)
    if not seen.get("version"):
        return WritebackResult("not_imported")  # never write before the first import of this plan
    dg = digest(desired)
    if state.get("digest") == dg:
        return WritebackResult("unchanged")
    if not isinstance(fetcher, SharePointFetcher):
        return _failed(engine, getattr(fetcher, "reason", "SharePoint not available"), dg)
    writer = WRITERS[settings.plan_writeback_mode]()
    for attempt in (1, 2):
        try:
            fetched = fetcher.fetch()
            with fetched.local_path() as local:
                cells = locate_task_cells(local)
            data = fetched.content or b""
        except PlanSourceError as exc:
            return _failed(engine, str(exc), dg)
        except Exception as exc:  # noqa: BLE001 - unreadable workbook: never write into it
            return _failed(engine, safe_error(exc), dg)
        changes = compute_changes(cells, desired)
        if not changes:
            if attempt == 2:
                return _conflict(engine, clock, fetched.stat, "after the file changed, nothing was left to write")
            _save_state(engine, {"digest": dg, "error": None})
            return WritebackResult("unchanged")
        clean = fetched.stat.version in (seen.get("version"), own.get("version"))
        try:
            meta = writer.write(fetcher, data, changes, fetched.stat.etag or "")
        except GraphError as exc:
            if exc.kind == "conflict" and attempt == 1:
                continue  # someone saved in between: re-read once
            if exc.kind == "conflict":
                return _conflict(engine, clock, fetched.stat, "the file changed again while writing")
            return _failed(engine, str(exc), dg)
        except PlanSourceError as exc:
            if exc.kind == "conflict" and attempt == 1:
                continue
            if exc.kind == "conflict":
                return _conflict(engine, clock, fetched.stat, "the file changed again while writing")
            return _failed(engine, str(exc), dg)
        return _written(engine, clock, fetcher, meta, changes, dg, clean, writer.mode)
    return WritebackResult("failed")  # pragma: no cover - the loop always returns


def _save_state(engine: Engine, value: dict) -> None:
    with Session(engine) as s, s.begin():
        set_state(s, STATE_KEY, json.dumps({**value, "at": utcnow_naive().isoformat()}))


def _failed(engine: Engine, error: str, dg: str) -> WritebackResult:
    """Graph or file problem: the database keeps every status; the next tick tries again (no event per tick)."""
    with Session(engine) as s, s.begin():
        old = _json_state(s, STATE_KEY)
        set_state(s, STATE_KEY, json.dumps({"digest": old.get("digest"), "error": error,
                                            "at": utcnow_naive().isoformat()}))
    log.warning("plan write-back failed", extra={"fields": {"event": "plan_writeback_failed"}})
    return WritebackResult("failed", error=error)


def _conflict(engine: Engine, clock: Clock, stat, why: str) -> WritebackResult:  # noqa: ANN001
    with Session(engine) as s, s.begin():
        record_event(s, actor=ACTOR, event_type="plan_writeback_conflict", sim_utc=to_naive_utc(clock.now()),
                     entity_type="plan", entity_id=stat.label,
                     after={"etag": stat.etag, "ctag": stat.version, "modified_by": stat.modified_by},
                     reason=f"write-back skipped: {why}; the database keeps every status")
        old = _json_state(s, STATE_KEY)
        set_state(s, STATE_KEY, json.dumps({"digest": old.get("digest"), "error": f"conflict: {why}",
                                            "at": utcnow_naive().isoformat()}))
    return WritebackResult("conflict", error=why)


def _written(engine: Engine, clock: Clock, fetcher: SharePointFetcher, meta: ItemMeta, changes: list[Change],
             dg: str, clean: bool, mode: str) -> WritebackResult:
    tasks = sorted({c.task_id for c in changes})
    version = meta.ctag or meta.etag
    with Session(engine) as s, s.begin():
        set_state(s, OWN_KEY, json.dumps({"version": version, "etag": meta.etag, "app_id": fetcher.client.app_id,
                                          "clean": clean, "at": utcnow_naive().isoformat()}))
        set_state(s, STATE_KEY, json.dumps({"digest": dg, "error": None, "at": utcnow_naive().isoformat()}))
        record_event(s, actor=ACTOR, event_type="plan_written_back", sim_utc=to_naive_utc(clock.now()),
                     entity_type="plan", entity_id=fetcher.label,
                     after={"tasks": tasks, "cells": len(changes), "etag": meta.etag, "ctag": meta.ctag, "mode": mode,
                            "clean": clean},  # task IDs and counts only, never cell text
                     reason="Status / % Complete / Comments written to the SharePoint plan")
    return WritebackResult("written", cells=len(changes), tasks=tasks)


# --- own writes and external changes (used by the plan watcher) ---------------------------------------------


def is_own_write(s: Session, stat) -> bool:  # noqa: ANN001 - PlanStat
    """The new version is our own clean write: the recorded version, or (SharePoint may re-tag after a write)
    the last change was made by our own application. Never when the write went into somebody's change."""
    own = _json_state(s, OWN_KEY)
    if not own.get("clean"):
        return False
    if stat.version == own.get("version"):
        return True
    # modified_by_app_id is only set when an application (no user) made the last change (graph_client.parse_meta)
    return bool(own.get("app_id")) and stat.modified_by_app_id == own.get("app_id")


def cutover_in_progress(s: Session, settings: Settings, clock: Clock) -> bool:
    from cutover.engine.cutover_start import effective_cutover_start

    started = s.scalar(select(func.count()).select_from(Task).where(Task.removed.is_(False),
                                                                    Task.status != NOT_STARTED)) or 0
    if started:
        return True
    start, _ = effective_cutover_start(s, settings)
    return start is not None and clock.now() >= start


def record_external_change(s: Session, settings: Settings, clock: Clock, *, label: str, old: dict, stat,  # noqa: ANN001
                           imported: bool) -> None:
    """Audit plan_changed_externally and raise the warning (caller commits)."""
    in_progress = cutover_in_progress(s, settings, clock)
    after = {"etag": stat.etag, "ctag": stat.version,
             "last_modified": stat.modified_utc.isoformat() if stat.modified_utc else None,
             "modified_by": stat.modified_by, "imported": imported, "cutover_in_progress": in_progress}
    record_event(s, actor="agent:plan_reload", event_type="plan_changed_externally", sim_utc=to_naive_utc(clock.now()),
                 entity_type="plan", entity_id=label, before={"etag": old.get("etag"), "ctag": old.get("version")},
                 after=after, reason="the SharePoint plan was changed by someone other than the agent")
    prev = _json_state(s, EXTERNAL_KEY)
    count = (prev.get("count", 0) if not prev.get("acknowledged", True) else 0) + 1
    set_state(s, EXTERNAL_KEY, json.dumps({**after, "old_etag": old.get("etag"), "label": label,
                                           "at": utcnow_naive().isoformat(), "count": count,
                                           "acknowledged": False}))


@dataclass(frozen=True)
class ExternalChange:
    at: datetime | None
    label: str
    modified_by: str | None
    last_modified: str | None
    old_etag: str | None
    new_etag: str | None
    in_progress: bool
    count: int
    acknowledged: bool


def external_change(s: Session) -> ExternalChange | None:
    """The latest external change, or None if there never was one."""
    d = _json_state(s, EXTERNAL_KEY)
    if not d:
        return None
    try:
        at = datetime.fromisoformat(d["at"]) if d.get("at") else None
    except (TypeError, ValueError):
        at = None
    return ExternalChange(at, str(d.get("label") or ""), d.get("modified_by"), d.get("last_modified"),
                          d.get("old_etag"), d.get("etag"), bool(d.get("cutover_in_progress")),
                          int(d.get("count") or 1), bool(d.get("acknowledged")))


def acknowledge_external_change(engine: Engine, cm: CutoverManagerActor, settings: Settings, *, clock: Clock) -> bool:
    """The Cutover Manager has seen the external-change warning (v0.27: checked here too). Audited.
    Returns False when there was nothing to acknowledge."""
    require_cutover_manager(cm, settings)
    actor = cm.audit_actor
    with Session(engine) as s, s.begin():
        d = _json_state(s, EXTERNAL_KEY)
        if not d or d.get("acknowledged"):
            return False
        set_state(s, EXTERNAL_KEY, json.dumps({**d, "acknowledged": True, "acknowledged_by": actor}))
        record_event(s, actor=actor, event_type="plan_external_change_acknowledged",
                     sim_utc=to_naive_utc(clock.now()), entity_type="plan", entity_id=str(d.get("label") or ""),
                     before={"acknowledged": False}, after={"acknowledged": True, "etag": d.get("etag")},
                     reason="external change of the SharePoint plan acknowledged by the Cutover Manager")
    return True


def writeback_status(s: Session, settings: Settings) -> dict:
    st = _json_state(s, STATE_KEY)
    return {"enabled": writeback_enabled(s, settings), "mode": settings.plan_writeback_mode,
            "error": st.get("error"), "at": st.get("at")}
