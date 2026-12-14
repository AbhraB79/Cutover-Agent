"""Excel implementation of PlanSource (openpyxl).

Only I/O lives here: find the task sheet and its header row, map columns by name,
record merged ranges, read the optional People / SupportTeams sheets. All rules
are applied afterwards by engine.plan_import.build_plan().
"""

from __future__ import annotations

import os
import tempfile
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from cutover.adapters.plan_base import (
    COLUMN_MAP,
    DEFAULT_SUMMARY_HEADERS,
    HEADER_LOOKUP,
    KEY_TO_HEADER,
    REQUIRED_KEYS,
    WRITABLE_KEYS,
    PersonRow,
    PlanData,
    PlanSource,
    RawRow,
    SupportTeamRow,
    normalise_header,
)

HEADER_SCAN_ROWS = 15  # a title block above the table is common in real plans
PEOPLE_SHEETS = {"people"}
SUPPORT_SHEETS = {"supportteams", "support teams", "support_teams"}
PEOPLE_COLUMNS = ("email", "name", "manager_email", "level", "role", "stream")  # stream: optional (FR-11)
# v0.24: the plan file is untrusted. Both caps are checked BEFORE openpyxl opens the workbook (every read and
# every write-back), so an oversized file or a zip bomb is refused instead of filling memory.
MAX_PLAN_BYTES = 10 * 1024 * 1024  # = control_requests.MAX_PAYLOAD_BYTES (the Test lab upload cap)
MAX_PLAN_UNZIPPED_BYTES = 100 * 1024 * 1024


class PlanTooLarge(ValueError):
    """The plan file (or its unzipped content) is over the cap; nothing was read."""


def check_workbook_limits(path: str | Path) -> None:
    """Raise PlanTooLarge when the file or its total unzipped size is over the caps.

    WHY a missing / non-zip file passes silently: openpyxl then raises exactly the error it raised before
    v0.24, so the audit reasons of a failed import stay word-for-word the same.
    """
    try:
        size = os.stat(path).st_size
    except OSError:
        return
    if size > MAX_PLAN_BYTES:
        raise PlanTooLarge(f"plan file too large ({size:,} bytes; max {MAX_PLAN_BYTES:,})")
    try:
        with zipfile.ZipFile(path) as zf:
            unzipped = sum(i.file_size for i in zf.infolist())
    except (zipfile.BadZipFile, OSError):
        return
    if unzipped > MAX_PLAN_UNZIPPED_BYTES:
        raise PlanTooLarge(f"plan workbook too large when unzipped ({unzipped:,} bytes; "
                           f"max {MAX_PLAN_UNZIPPED_BYTES:,})")


def _clean(value: Any) -> Any:
    """Strip strings; treat blank strings as empty cells."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class ExcelPlanSource(PlanSource):
    def __init__(self, path: str | Path, summary_headers: Mapping[str, str] | None = None) -> None:
        """summary_headers: canonical key ('parent_id' / 'completion_mode', Phase 18: 'reviewed' / 'category')
        -> header text in the sheet. Default: DEFAULT_SUMMARY_HEADERS. Production code builds it from
        settings (make_plan_source). All four are optional: a plan without them reads exactly as before."""
        self.path = Path(path)
        self.summary_headers = dict(summary_headers or DEFAULT_SUMMARY_HEADERS)

    # --- reading ----------------------------------------------------------------

    def load_tasks(self) -> PlanData:
        # data_only=True: read the values Excel last calculated, not formula text (nothing is evaluated).
        check_workbook_limits(self.path)
        wb = openpyxl.load_workbook(self.path, data_only=True)
        try:
            data = PlanData(source=self.path.name)
            extra = {normalise_header(h): k for k, h in self.summary_headers.items()}
            located = _locate_task_sheet(wb, extra)
            if located is None:
                data.missing_required = [KEY_TO_HEADER[k] for k in REQUIRED_KEYS]
                data.notes.append("No sheet with a 'Task ID' header row was found")
                return data
            ws, header_row, cols = located

            data.missing_required = [KEY_TO_HEADER[k] for k in REQUIRED_KEYS if k not in cols]
            optional_missing = [h for h, k in COLUMN_MAP.items() if k not in cols and k not in REQUIRED_KEYS]
            if optional_missing:
                data.notes.append("Optional column(s) not present: " + ", ".join(optional_missing))

            merged_rows, continuation_rows = _merged_rows(ws)
            for row_idx, cells in enumerate(
                ws.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1
            ):
                values = {k: _clean(cells[c - 1]) if c - 1 < len(cells) else None for k, c in cols.items()}
                if all(v is None for v in values.values()):
                    continue  # fully empty (often trailing formatted rows)
                data.rows.append(RawRow(
                    sheet_row=row_idx,
                    values=values,
                    merged=row_idx in merged_rows,
                    merge_continuation=row_idx in continuation_rows,
                ))

            data.people = self._read_people(wb, data)
            data.support_teams = self._read_support_teams(wb, data)
            return data
        finally:
            wb.close()

    def _read_people(self, wb: Workbook, data: PlanData) -> list[PersonRow]:
        ws = _find_sheet(wb, PEOPLE_SHEETS)
        if ws is None:
            data.notes.append("Optional sheet 'People' not found")
            return []
        out = []
        for row_idx, rec in _records(ws):
            out.append(PersonRow(sheet_row=row_idx, **{c: _str(rec.get(c)) for c in PEOPLE_COLUMNS}))
        return out

    def _read_support_teams(self, wb: Workbook, data: PlanData) -> list[SupportTeamRow]:
        ws = _find_sheet(wb, SUPPORT_SHEETS)
        if ws is None:
            data.notes.append("Optional sheet 'SupportTeams' not found")
            return []
        return [SupportTeamRow(sheet_row=r, key=_str(rec.get("key")), email=_str(rec.get("email")))
                for r, rec in _records(ws)]

    # --- writing ----------------------------------------------------------------

    def update_task(self, task_id: str, fields: Mapping[str, Any]) -> None:
        self.update_tasks({task_id: fields})

    def update_tasks(self, changes: Mapping[str, Mapping[str, Any]] | Callable[[str, dict[str, Any]],
                     Mapping[str, Any] | None]) -> int:
        """Write agent-owned fields of several tasks in ONE load/save (atomic). Returns rows written.

        changes is either {task_id: fields} (every id must exist) or a function
        (task_id, current writable values) -> fields or None, applied to every row with a Task ID.
        """
        check_workbook_limits(self.path)
        wb = openpyxl.load_workbook(self.path)  # not data_only: keep formulas intact
        try:
            located = _locate_task_sheet(wb)
            if located is None:
                raise KeyError("no task sheet in the plan")
            ws, header_row, cols = located
            id_col = cols["task_id"]
            rows = {_str(ws.cell(row=r, column=id_col).value): r for r in range(header_row + 1, ws.max_row + 1)}
            rows.pop(None, None)
            if callable(changes):
                current = {tid: {k: ws.cell(row=r, column=cols[k]).value for k in WRITABLE_KEYS if k in cols}
                           for tid, r in rows.items()}
                plan = {tid: f for tid in rows if (f := changes(tid, current[tid]))}
            else:
                plan = dict(changes)
                unknown = [tid for tid in plan if tid not in rows]
                if unknown:
                    raise KeyError(unknown[0] if len(unknown) == 1 else unknown)
            for fields in plan.values():
                bad = set(fields) - WRITABLE_KEYS
                if bad:
                    raise ValueError(f"fields not writable to the plan: {sorted(bad)}")
                missing = [KEY_TO_HEADER[k] for k in fields if k not in cols]
                if missing:
                    raise ValueError(f"plan has no column(s) {missing}")
            for tid, fields in plan.items():
                for key, value in fields.items():
                    ws.cell(row=rows[tid], column=cols[key]).value = value
            if plan:
                self._atomic_save(wb)
            return len(plan)
        finally:
            wb.close()

    def shift_dates(self, delta: timedelta, tz: ZoneInfo, *, time_cells: bool = False) -> ShiftResult:
        """Move the Start/End date+time cells of every Task-ID row by delta, in ONE atomic save.

        WHY a separate method: update_tasks may write only agent-owned fields (WRITABLE_KEYS);
        planned dates are plan-owned. This is their only write path for a LOCAL file: the Test lab's
        "shift all planned dates" (test mode only, after a backup) and, v0.28, the Cutover Manager's
        production schedule shift. Nothing else in the row changes.
        Cells are read exactly as the import reads them (combine_datetime), and the arithmetic is done
        in UTC, so a shift across a daylight-saving change keeps every task at the same real distance
        from the cutover start. A date the import cannot read either is left alone and reported.
        time_cells (v0.28 production shift only; the Test lab keeps False): see _write_pair.
        """
        check_workbook_limits(self.path)
        wb = openpyxl.load_workbook(self.path)  # not data_only: keep formulas intact
        try:
            outcome = _shift_workbook(wb, delta, tz, time_cells=time_cells)
            if outcome.result.rows_shifted:
                self._atomic_save(wb)
            return outcome.result
        finally:
            wb.close()

    def _atomic_save(self, wb: Workbook) -> None:
        """Save to a temp file next to the plan, then rename over it.

        WHY: a crash halfway through a direct save would leave a corrupt plan.
        os.replace is atomic on the same filesystem, so readers see old or new, never half.
        """
        fd, tmp = tempfile.mkstemp(prefix=".~plan-", suffix=".xlsx", dir=self.path.parent)
        os.close(fd)
        try:
            wb.save(tmp)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def make_plan_source(settings, path: str | Path | None = None) -> ExcelPlanSource:  # noqa: ANN001 - Settings
    """The Excel plan source with the optional-column header names from settings (Phase 12, Phase 18)."""
    return ExcelPlanSource(path or settings.plan_path, {"parent_id": settings.plan_parent_column,
                                                        "completion_mode": settings.plan_completion_mode_column,
                                                        "reviewed": settings.plan_reviewed_column,
                                                        "category": settings.plan_category_column})



@dataclass(frozen=True)
class TaskCells:
    """Where the agent-owned cells of each task are (v0.26 SharePoint write-back; read-only helper).

    sheet: the task sheet's title; cols: WRITABLE key -> 1-based column (only the columns the plan has);
    rows: Task ID -> 1-based row; values: Task ID -> {key: current cell value}."""

    sheet: str
    cols: dict[str, int]
    rows: dict[str, int]
    values: dict[str, dict[str, Any]]


def locate_task_cells(path: str | Path) -> TaskCells:
    """Find the Status / % Complete / Comments cells of every Task-ID row, exactly as update_tasks() finds them
    (same sheet, header and Task ID rules). Reads only; the same workbook caps apply first."""
    check_workbook_limits(path)
    wb = openpyxl.load_workbook(path)  # not data_only: the stored cell values, as update_tasks sees them
    try:
        located = _locate_task_sheet(wb)
        if located is None:
            raise KeyError("no task sheet in the plan")
        ws, header_row, cols = located
        writable = {k: c for k, c in cols.items() if k in WRITABLE_KEYS}
        rows: dict[str, int] = {}
        values: dict[str, dict[str, Any]] = {}
        for r in range(header_row + 1, ws.max_row + 1):
            tid = _str(ws.cell(row=r, column=cols["task_id"]).value)
            if tid is None or tid in rows:
                continue
            rows[tid] = r
            values[tid] = {k: ws.cell(row=r, column=c).value for k, c in writable.items()}
        return TaskCells(ws.title, writable, rows, values)
    finally:
        wb.close()

# --- helpers --------------------------------------------------------------------

_DATE_PAIRS = (("start_date", "start_time"), ("end_date", "end_time"))


@dataclass(frozen=True)
class ShiftResult:
    rows_shifted: int
    skipped: list[str] = field(default_factory=list)  # Task IDs with a date the import cannot read either


@dataclass(frozen=True)
class DateMove:
    """One planned moment that moves (v0.28 preview: first start / last end, daylight-saving crossings)."""

    task_id: str
    which: str  # "start_date" | "end_date"
    old: datetime  # aware, in the plan's TIMEZONE
    new: datetime


@dataclass(frozen=True)
class ShiftOutcome:
    result: ShiftResult
    moves: list[DateMove]
    undated: list[str]  # Task IDs with no date cell at all (nothing to move)


def _shift_workbook(wb: Workbook, delta: timedelta, tz: ZoneInfo, *, time_cells: bool = False) -> ShiftOutcome:
    """THE shift of the four date/time columns of every Task-ID row of an open workbook (caller saves).
    Shared by ExcelPlanSource.shift_dates (Test lab, local production shift) and shift_workbook_bytes
    (v0.28 SharePoint upload); the golden test pins its output (tests/test_schedule_shift_golden.py)."""
    from cutover.engine.plan_import import combine_datetime  # the import's own reading of these cells

    located = _locate_task_sheet(wb)
    if located is None:
        raise KeyError("no task sheet in the plan")
    ws, header_row, cols = located
    shifted, skipped, moves, undated = 0, set(), [], []
    for r in range(header_row + 1, ws.max_row + 1):
        task_id = _str(ws.cell(row=r, column=cols["task_id"]).value)
        if task_id is None:
            continue  # section headers and the row without an ID are never touched
        changed, any_date = False, False
        for date_key, time_key in _DATE_PAIRS:
            if date_key not in cols:
                continue
            dcell = ws.cell(row=r, column=cols[date_key])
            tcell = ws.cell(row=r, column=cols[time_key]) if time_key in cols else None
            try:
                old = combine_datetime(dcell.value, tcell.value if tcell is not None else None, tz)
            except ValueError:
                skipped.add(task_id)
                any_date = True
                continue
            if old is None:
                continue  # no date: nothing planned to move
            any_date = True
            new = (old.astimezone(UTC) + delta).astimezone(tz)
            _write_pair(dcell, tcell, new.replace(tzinfo=None), time_cells=time_cells)
            moves.append(DateMove(task_id, date_key, old, new))
            changed = True
        shifted += changed
        if not any_date:
            undated.append(task_id)
    return ShiftOutcome(ShiftResult(rows_shifted=shifted, skipped=sorted(skipped)), moves, undated)


def shift_workbook_bytes(data: bytes, delta: timedelta, tz: ZoneInfo, *,
                         time_cells: bool = False) -> tuple[bytes, ShiftOutcome]:
    """v0.28: the same shift on an in-memory copy (preview, and the SharePoint upload). Returns the new bytes
    (the input unchanged when nothing moves) and the outcome. Size caps first, as for every workbook read."""
    import io

    check_workbook_bytes(data)
    wb = openpyxl.load_workbook(io.BytesIO(data))  # not data_only: keep formulas intact
    try:
        outcome = _shift_workbook(wb, delta, tz, time_cells=time_cells)
        if not outcome.result.rows_shifted:
            return data, outcome
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue(), outcome
    finally:
        wb.close()


# v0.28: parts openpyxl does not keep when it re-saves a workbook (charts, drawings, images, pivot tables). A plan
# with any of them is never re-saved by the agent's SharePoint upload (the schedule shift refuses instead).
UPLOAD_UNSAFE_PARTS = {"xl/charts/": "charts", "xl/drawings/": "drawings", "xl/media/": "images",
                       "xl/pivotTables/": "pivot tables", "xl/pivotCache/": "pivot tables"}


def upload_unsafe_parts(data: bytes) -> list[str]:
    """Names of the workbook features (by zip part) an openpyxl re-save would drop; [] when none (v0.28)."""
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
    except zipfile.BadZipFile:
        return []
    return sorted({label for prefix, label in UPLOAD_UNSAFE_PARTS.items() if any(n.startswith(prefix) for n in names)})


# v0.28: workbook features counted in the RAW XML of the file (namespace prefixes tolerated), so a feature that
# openpyxl silently drops on load (for example an x14 data validation) still shows up as a difference.
_FEATURE_PATTERNS = {
    "data validations": r"<(?:\w+:)?dataValidation\b",
    "conditional formats": r"<(?:\w+:)?conditionalFormatting\b",
    "merged ranges": r"<(?:\w+:)?mergeCell\b",
    "defined names": r"<(?:\w+:)?definedName\b",
    "sheet protection": r"<(?:\w+:)?sheetProtection\b",
    "hidden sheets": r"\bstate=\"(?:hidden|veryHidden)\"",
}


def workbook_features(data: bytes) -> dict[str, int]:
    """Counts of the workbook features an openpyxl re-save can alter (sheet XML + workbook.xml)."""
    import io
    import re

    counts = dict.fromkeys(_FEATURE_PATTERNS, 0)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if not (name == "xl/workbook.xml" or (name.startswith("xl/worksheets/") and name.endswith(".xml"))):
                continue
            text = zf.read(name).decode("utf-8", errors="replace")
            for label, pattern in _FEATURE_PATTERNS.items():
                counts[label] += len(re.findall(pattern, text))
    return counts


def sheet_values(data: bytes) -> dict[str, dict[tuple[int, int], Any]]:
    """Every non-empty stored cell value per sheet (not data_only: formulas stay formulas). For verification."""
    import io

    wb = openpyxl.load_workbook(io.BytesIO(data))
    try:
        return {ws.title: {(c.row, c.column): c.value for row in ws.iter_rows() for c in row
                           if c.value is not None} for ws in wb.worksheets}
    finally:
        wb.close()


def schedule_cells(data: bytes) -> set[tuple[str, int, int]]:
    """(sheet, row, column) of the four date/time cells of every Task-ID row: the ONLY cells a schedule shift may
    change (v0.28)."""
    import io

    wb = openpyxl.load_workbook(io.BytesIO(data))
    try:
        located = _locate_task_sheet(wb)
        if located is None:
            return set()
        ws, header_row, cols = located
        keys = [cols[k] for pair in _DATE_PAIRS for k in pair if k in cols]
        out = set()
        for r in range(header_row + 1, ws.max_row + 1):
            if _str(ws.cell(row=r, column=cols["task_id"]).value) is not None:
                out.update((ws.title, r, c) for c in keys)
        return out
    finally:
        wb.close()


def schedule_guard(original: bytes, shifted: bytes) -> list[str]:
    """Why `shifted` is NOT a pure schedule shift of `original` ([] when it is): any changed cell outside the four
    date/time columns of Task-ID rows, any added / removed sheet, any changed workbook feature count."""
    problems = []
    before, after = sheet_values(original), sheet_values(shifted)
    if set(before) != set(after):
        problems.append("the sheets differ")
    allowed = schedule_cells(original)
    for sheet in set(before) & set(after):
        a, b = before[sheet], after[sheet]
        changed = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
        outside = {(sheet, r, c) for r, c in changed} - allowed
        if outside:
            problems.append(f"{len(outside)} cell(s) outside the four date/time columns would change")
    fa, fb = workbook_features(original), workbook_features(shifted)
    problems += [f"{label} would change ({fa[label]} -> {fb[label]})" for label in fa if fa[label] != fb[label]]
    return problems


def check_workbook_bytes(data: bytes) -> None:
    """check_workbook_limits for bytes held in memory (v0.28)."""
    import io

    if len(data) > MAX_PLAN_BYTES:
        raise PlanTooLarge(f"plan file too large ({len(data):,} bytes; max {MAX_PLAN_BYTES:,})")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            unzipped = sum(i.file_size for i in zf.infolist())
    except zipfile.BadZipFile:
        return
    if unzipped > MAX_PLAN_UNZIPPED_BYTES:
        raise PlanTooLarge(f"plan workbook too large when unzipped ({unzipped:,} bytes; "
                           f"max {MAX_PLAN_UNZIPPED_BYTES:,})")


def _write_pair(dcell, tcell, new: datetime, *, time_cells: bool = False) -> None:  # noqa: ANN001 - cells
    """Write a shifted local datetime back into a date cell and its (optional) time cell, keeping
    each cell's kind: text time stays text, a time value stays a time value. A text date becomes a
    real date (it imports to the same moment; only its display format may change).

    time_cells (v0.28 production shift only): a real date cell whose number format shows NO time, next to a
    blank Time cell, keeps a plain date and the time goes into the Time cell as HH:MM (blank stays blank at
    00:00). Without it (the Test lab, unchanged) the time would be written INTO the date cell, where a
    date-only format hides it. A date cell whose format shows a time keeps its time inside, as before."""
    old_date, old_time = dcell.value, tcell.value if tcell is not None else None
    has_time = old_time not in (None, "")
    if time_cells and tcell is not None and isinstance(old_date, datetime) and not has_time \
            and not format_shows_time(dcell.number_format):
        dcell.value = datetime(new.year, new.month, new.day)
        if new.time() != time(0):
            tcell.value = new.strftime("%H:%M")
        return
    if tcell is None or (isinstance(old_date, datetime) and not has_time):
        # the time lives inside the date cell (or there is no time column): one datetime value
        dcell.value = new if isinstance(old_date, datetime) or new.time() != time(0) else new.date()
        return
    dcell.value = datetime(new.year, new.month, new.day) if isinstance(old_date, datetime) else new.date()
    if has_time:
        tcell.value = _same_kind_time(old_time, new.time())
    elif new.time() != time(0):
        tcell.value = new.strftime("%H:%M")


def format_shows_time(number_format: str | None) -> bool:
    """Does an Excel number format display a time of day (hours, seconds or AM/PM)? Quoted text, escaped
    characters and [colour]/[$-locale] sections are ignored; [h]/[mm]/[ss] elapsed-time codes count.
    'm' alone is NOT a time (it is the month in yyyy-mm-dd)."""
    import re

    fmt = (number_format or "").split(";")[0]
    fmt = re.sub(r'"[^"]*"', "", fmt)  # literal text
    fmt = re.sub(r"\\.", "", fmt)  # escaped characters such as \- (the cell format yyyy\-mm\-dd)
    fmt = re.sub(r"\[(?![hms]+\])[^\]]*\]", "", fmt, flags=re.I)  # [Red], [$-409]; keep [h] [mm] [ss]
    return bool(re.search(r"[hs]|am/pm|a/p", fmt, flags=re.I))


def schedule_findings(data: bytes, tz: ZoneInfo) -> tuple[list[str], list[str]]:
    """v0.28 preview warnings (read-only; never block): (Task IDs whose planned end is before their start,
    Task IDs with a date cell holding a time that its number format hides, next to a blank or missing Time
    cell). Cells are read exactly as the import reads them."""
    import io

    from cutover.engine.plan_import import combine_datetime

    wb = openpyxl.load_workbook(io.BytesIO(data))
    try:
        located = _locate_task_sheet(wb)
        if located is None:
            return [], []
        ws, header_row, cols = located
        end_before, hidden = [], []
        for r in range(header_row + 1, ws.max_row + 1):
            task_id = _str(ws.cell(row=r, column=cols["task_id"]).value)
            if task_id is None:
                continue
            when = {}
            for date_key, time_key in _DATE_PAIRS:
                if date_key not in cols:
                    continue
                dcell = ws.cell(row=r, column=cols[date_key])
                tval = ws.cell(row=r, column=cols[time_key]).value if time_key in cols else None
                if isinstance(dcell.value, datetime) and dcell.value.time() != time(0) and tval in (None, "") \
                        and not format_shows_time(dcell.number_format) and task_id not in hidden:
                    hidden.append(task_id)
                try:
                    when[date_key] = combine_datetime(dcell.value, tval, tz)
                except ValueError:
                    when[date_key] = None
            if when.get("start_date") and when.get("end_date") and when["end_date"] < when["start_date"]:
                end_before.append(task_id)
        return end_before, hidden
    finally:
        wb.close()


def planned_instants(data: bytes, tz: ZoneInfo) -> dict[tuple[str, str], datetime | None]:
    """(Task ID, start_date | end_date) -> the instant the import reads (v0.28 read-back verification: compares
    moments, not cell layouts). An unreadable cell maps to None."""
    import io

    from cutover.engine.plan_import import combine_datetime

    wb = openpyxl.load_workbook(io.BytesIO(data))
    try:
        located = _locate_task_sheet(wb)
        if located is None:
            return {}
        ws, header_row, cols = located
        out = {}
        for r in range(header_row + 1, ws.max_row + 1):
            task_id = _str(ws.cell(row=r, column=cols["task_id"]).value)
            if task_id is None:
                continue
            for date_key, time_key in _DATE_PAIRS:
                if date_key not in cols:
                    continue
                tval = ws.cell(row=r, column=cols[time_key]).value if time_key in cols else None
                try:
                    out[(task_id, date_key)] = combine_datetime(ws.cell(row=r, column=cols[date_key]).value, tval, tz)
                except ValueError:
                    out[(task_id, date_key)] = None
        return out
    finally:
        wb.close()


def _same_kind_time(old: Any, t: time) -> Any:
    if isinstance(old, datetime):
        return datetime.combine(old.date(), t)
    if isinstance(old, time):
        return t
    if isinstance(old, timedelta):
        return timedelta(hours=t.hour, minutes=t.minute, seconds=t.second)
    return t.strftime("%H:%M:%S" if t.second else "%H:%M")


def _str(value: Any) -> str | None:
    value = _clean(value)
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def _find_sheet(wb: Workbook, names: set[str]) -> Worksheet | None:
    for ws in wb.worksheets:
        if normalise_header(ws.title) in names:
            return ws
    return None


def _locate_task_sheet(wb: Workbook, extra: Mapping[str, str] | None = None,
                       ) -> tuple[Worksheet, int, dict[str, int]] | None:
    """First sheet (not People/SupportTeams) with a 'Task ID' header in its top rows.

    extra: more normalised header -> key pairs (the optional Phase 12 summary and Phase 18 Reviewed /
    Category columns; only the reader passes them, write-back never touches those columns).
    Returns (sheet, header_row, canonical key -> 1-based column index).
    """
    lookup = {**(extra or {}), **HEADER_LOOKUP}  # a standard column name always wins
    skip = PEOPLE_SHEETS | SUPPORT_SHEETS
    for ws in wb.worksheets:
        if normalise_header(ws.title) in skip:
            continue
        for row_idx, cells in enumerate(ws.iter_rows(max_row=HEADER_SCAN_ROWS, values_only=True), start=1):
            cols: dict[str, int] = {}
            for col_idx, cell in enumerate(cells, start=1):
                key = lookup.get(normalise_header(cell))
                if key and key not in cols:
                    cols[key] = col_idx
            if "task_id" in cols:
                return ws, row_idx, cols
    return None


def _merged_rows(ws: Worksheet) -> tuple[set[int], set[int]]:
    """Rows touched by merged ranges, and rows that are not the top of a vertical merge."""
    merged: set[int] = set()
    continuation: set[int] = set()
    for rng in ws.merged_cells.ranges:
        merged.update(range(rng.min_row, rng.max_row + 1))
        continuation.update(range(rng.min_row + 1, rng.max_row + 1))
    return merged, continuation


def _records(ws: Worksheet):
    """Yield (sheet_row, {normalised_header: value}) for a simple table with headers in row 1."""
    rows = ws.iter_rows(values_only=True)
    header = next(rows, None)
    if header is None:
        return
    keys = [normalise_header(h).replace(" ", "_") for h in header]
    for row_idx, cells in enumerate(rows, start=2):
        rec = {k: _clean(v) for k, v in zip(keys, cells, strict=False) if k}
        if any(v is not None for v in rec.values()):
            yield row_idx, rec
