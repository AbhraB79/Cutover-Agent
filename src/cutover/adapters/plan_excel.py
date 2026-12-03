"""Excel implementation of PlanSource (openpyxl).

Only I/O lives here: find the task sheet and its header row, map columns by name,
record merged ranges, read the optional People / SupportTeams sheets. All rules
are applied afterwards by engine.plan_import.build_plan().
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from cutover.adapters.plan_base import (
    COLUMN_MAP,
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


def _clean(value: Any) -> Any:
    """Strip strings; treat blank strings as empty cells."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class ExcelPlanSource(PlanSource):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    # --- reading ----------------------------------------------------------------

    def load_tasks(self) -> PlanData:
        # data_only=True: read the values Excel last calculated, not formula text.
        wb = openpyxl.load_workbook(self.path, data_only=True)
        try:
            data = PlanData(source=self.path.name)
            located = _locate_task_sheet(wb)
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


# --- helpers --------------------------------------------------------------------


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


def _locate_task_sheet(wb: Workbook) -> tuple[Worksheet, int, dict[str, int]] | None:
    """First sheet (not People/SupportTeams) with a 'Task ID' header in its top rows.

    Returns (sheet, header_row, canonical key -> 1-based column index).
    """
    skip = PEOPLE_SHEETS | SUPPORT_SHEETS
    for ws in wb.worksheets:
        if normalise_header(ws.title) in skip:
            continue
        for row_idx, cells in enumerate(ws.iter_rows(max_row=HEADER_SCAN_ROWS, values_only=True), start=1):
            cols: dict[str, int] = {}
            for col_idx, cell in enumerate(cells, start=1):
                key = HEADER_LOOKUP.get(normalise_header(cell))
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
