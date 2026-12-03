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
