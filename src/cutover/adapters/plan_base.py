"""PlanSource interface and the raw data it returns.

WHY split "reading" from "rules": an adapter (Excel now, Smartsheet/Graph later)
only turns its storage into plain RawRow values. All cutover rules (headers,
durations, dependencies, quarantine) live once in engine/plan_import.py and are
unit-tested without any file. Swapping the source never changes the rules.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Plan column header (as written in the sheet) -> canonical key used everywhere in code.
COLUMN_MAP: dict[str, str] = {
    "Row #": "row_no",
    "Task ID": "task_id",
    "Task Name": "task_name",
    "System Details": "system",
    "Cutover Phase": "phase",
    "Assigned To": "assigned_to",
    "Backup": "backup",
    "Predecessors": "predecessors",
    "Start Date": "start_date",
    "Start Time": "start_time",
    "End Date": "end_date",
    "End Time": "end_time",
    "Duration": "duration",
    "Stream": "stream",
    "Status": "status",
    "% Complete": "percent_complete",
    "Comments": "comments",
    "Team": "team",
    "Plan": "plan",
    # new optional columns
    "Primary Email": "primary_email",
    "Backup Email": "backup_email",
    "Support Team Email": "support_team_email",
    "Critical (Y/N)": "critical",
}

# Phase 12 summary-task columns: optional, and their header names are settings
# (PLAN_PARENT_COLUMN / PLAN_COMPLETION_MODE_COLUMN). They are deliberately NOT in COLUMN_MAP:
# a plan without them must read exactly as before (no new "optional column missing" note).
SUMMARY_KEYS: tuple[str, ...] = ("parent_id", "completion_mode")
# Phase 18: "Reviewed" / "Category", optional the same way (header names: PLAN_REVIEWED_COLUMN /
# PLAN_CATEGORY_COLUMN). INFORMATION ONLY: shown on the Dashboard, never used by any rule.
INFO_KEYS: tuple[str, ...] = ("reviewed", "category")
DEFAULT_SUMMARY_HEADERS: dict[str, str] = {"parent_id": "Parent Task ID", "completion_mode": "Completion Mode",
                                           "reviewed": "Reviewed", "category": "Category"}

# Without these the rows cannot be classified (task / header / invalid) or linked.
REQUIRED_KEYS: tuple[str, ...] = ("task_id", "task_name", "system", "phase", "predecessors")

# Columns the agent may write back to the plan. Everything else is planner-owned.
WRITABLE_KEYS: frozenset[str] = frozenset({"status", "percent_complete", "comments"})


def normalise_header(text: Any) -> str:
    """'  task   id ' -> 'task id': header matching ignores case and extra spaces."""
    return " ".join(str(text).split()).casefold() if text is not None else ""


HEADER_LOOKUP: dict[str, str] = {normalise_header(h): k for h, k in COLUMN_MAP.items()}
KEY_TO_HEADER: dict[str, str] = {k: h for h, k in COLUMN_MAP.items()}


@dataclass(frozen=True)
class RawRow:
    """One sheet row as canonical key -> cell value (strings stripped, '' -> None).

    merged: some cell of this row belongs to a merged range spanning several rows.
    merge_continuation: this row is NOT the top row of such a range, i.e. the
    merged cell values belong to the row above.
    """

    sheet_row: int
    values: Mapping[str, Any]
    merged: bool = False
    merge_continuation: bool = False

    def get(self, key: str) -> Any:
        return self.values.get(key)


@dataclass(frozen=True)
class PersonRow:
    sheet_row: int
    email: str | None
    name: str | None = None
    manager_email: str | None = None
    level: str | None = None
    role: str | None = None
    stream: str | None = None  # Workstream Lead only: the stream they lead (FR-11 escalation)


@dataclass(frozen=True)
class SupportTeamRow:
    sheet_row: int
    key: str | None
    email: str | None


@dataclass
class PlanData:
    """Everything a PlanSource read, before any rule is applied."""

    source: str
    rows: list[RawRow] = field(default_factory=list)
    people: list[PersonRow] = field(default_factory=list)
    support_teams: list[SupportTeamRow] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)  # header names; fatal
    notes: list[str] = field(default_factory=list)  # source-level warnings


class PlanSource(ABC):
    """Where the cutover plan lives."""

    @abstractmethod
    def load_tasks(self) -> PlanData:
        """Read the whole plan (tasks plus optional People/SupportTeams)."""

    @abstractmethod
    def update_task(self, task_id: str, fields: Mapping[str, Any]) -> None:
        """Write agent-owned fields (WRITABLE_KEYS) of one task back to the plan.

        Raises KeyError for an unknown task, ValueError for a non-writable field.
        """
