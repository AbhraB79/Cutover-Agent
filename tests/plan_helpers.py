"""Helpers to build small plan workbooks for tests (import: from plan_helpers import ...)."""

from __future__ import annotations

from pathlib import Path

import openpyxl

_SAMPLE_NAME = Path("sample") / "Cutover_Sample_File.xlsx"
# Repo checkout first; inside the containers ./data is mounted at /data instead.
SAMPLE_PLAN = next(
    (p for p in (Path(__file__).resolve().parents[1] / "data" / _SAMPLE_NAME, Path("/data") / _SAMPLE_NAME)
     if p.exists()),
    Path(__file__).resolve().parents[1] / "data" / _SAMPLE_NAME,
)

BASE_HEADERS = [
    "Row #", "Task ID", "Task Name", "System Details", "Cutover Phase", "Assigned To", "Backup",
    "Predecessors", "Start Date", "Start Time", "End Date", "End Time", "Duration", "Stream",
    "Status", "% Complete", "Comments", "Team", "Plan",
]
NEW_HEADERS = ["Primary Email", "Backup Email", "Support Team Email", "Critical (Y/N)"]


def write_plan(
    path: Path,
    rows: list[dict],
    *,
    headers: list[str] | None = None,
    people: list[dict] | None = None,
    support_teams: list[dict] | None = None,
    merges: list[str] = (),
) -> Path:
    """Build a small plan workbook. rows are dicts keyed by header name."""
    headers = headers or BASE_HEADERS + NEW_HEADERS
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plan"
    ws.append(headers)
    for r in rows:
        ws.append([r.get(h) for h in headers])
    for rng in merges:
        ws.merge_cells(rng)
    if people is not None:
        ps = wb.create_sheet("People")
        cols = ["email", "name", "manager_email", "level", "role", "stream"]
        ps.append(cols)
        for p in people:
            ps.append([p.get(c) for c in cols])
    if support_teams is not None:
        ss = wb.create_sheet("SupportTeams")
        ss.append(["key", "email"])
        for s in support_teams:
            ss.append([s.get("key"), s.get("email")])
    wb.save(path)
    return path


class FixedClock:
    """A Clock that returns a settable time (tests move it explicitly)."""

    def __init__(self, dt):
        self.dt = dt

    def now(self):
        return self.dt


# --- Phase 12: summary tasks ---------------------------------------------------------------

SUMMARY_HEADERS = BASE_HEADERS + NEW_HEADERS + ["Parent Task ID", "Completion Mode"]


def summary_task(tid: str, name: str | None = None, *, parent: str | None = None, mode: str | None = None,
                 preds: str | None = None, start: str | None = None, duration: str | None = "1h",
                 email: str | None = "ann@example.com", **extra) -> dict:
    """One row of a generated plan with the two Phase 12 columns."""
    r = {"Task ID": tid, "Task Name": name or f"Task {tid}", "System Details": "S4", "Cutover Phase": "Go-Live",
         "Predecessors": preds, "Duration": duration, "Status": "Not Started", "Stream": "Finance",
         "Assigned To": "Ann" if email else None, "Primary Email": email, "Parent Task ID": parent,
         "Completion Mode": mode}
    if start:
        r["Start Date"], r["Start Time"] = start.split(" ")
    r.update(extra)
    return r


def auto_parent_plan(n_children: int = 19, *, start: str = "2026-01-10 06:00") -> list[dict]:
    """P (Auto) with children C01..Cnn in a chain, then a successor S that waits on P."""
    rows = [summary_task("P", "Data migration", mode="Auto", duration=None, email=None)]
    for i in range(1, n_children + 1):
        rows.append(summary_task(f"C{i:02d}", parent="P", preds=f"C{i - 1:02d}" if i > 1 else None,
                                 start=start if i == 1 else None, duration="30m"))
    rows.append(summary_task("S", "After migration", preds="P", duration="1h"))
    return rows
