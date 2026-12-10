"""FR-01 plan ingestion rules: turn raw plan rows into validated tasks.

Pure functions only (no I/O, no clock), so every rule is unit-tested.

Row classification (Task ID is the key):
- task:          has a Task ID.
- continuation:  no Task ID / name / task data, and sits inside a merged range
                 started by the task above (e.g. a second Team value). Its team is
                 stored on that task as an informational "extra team".
- header:        no Task ID, System Details, Cutover Phase or Predecessors.
                 Stream, Team and Duration are ignored (sample rows #14/#35 carry a
                 Stream, row #7 a stray Duration -> warning). Label = Task Name and
                 becomes the 'section' of following tasks.
- invalid:       no Task ID but some task data -> error, not imported.

Dependency problems (unknown predecessor, cycle, duplicate Task ID) QUARANTINE the
affected task and everything depending on it, so they can never become ready, and
the rest imports. With strict=True (IMPORT_STRICT) they fail the whole import.

Phase 12 summary tasks (optional columns "Parent Task ID" / "Completion Mode"): a task is a
summary task when another row names it as its parent. Hierarchy problems (unknown parent, a
task naming itself, a parent loop) quarantine the tasks involved, exactly like dependency
problems. An Auto summary task has no duration of its own; missing planned dates are derived
from its children. A plan without these columns imports exactly as before.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from cutover.adapters.plan_base import KEY_TO_HEADER, PersonRow, PlanData, RawRow, SupportTeamRow
from cutover.engine.access import Role

DEFAULT_STATUS = "Not Started"
AUTO, MANUAL = "Auto", "Manual"  # Completion Mode values (blank = Manual)
REVIEWED_YES, REVIEWED_NO = "Yes", "No"  # Phase 18 Reviewed values (read only by task_repo.release_gates)
_REVIEWED_YES = frozenset({"yes", "y", "true", "1"})
_REVIEWED_NO = frozenset({"no", "n", "false", "0"})
# Phase 12 report codes about summary tasks (shown together in the Plan page / Test lab report)
SUMMARY_CODES = frozenset({
    "unknown_parent", "parent_self", "parent_cycle", "parent_case_mismatch", "bad_completion_mode",
    "auto_without_children", "summary_manual", "summary_predecessors_not_inherited", "summary_duration_ignored"})
_TASK_DATA_KEYS = ("system", "phase", "predecessors")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DURATION_RE = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)$", re.IGNORECASE
)
_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d")
_TIME_FORMATS = ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p")


# --- report types -------------------------------------------------------------


@dataclass
class ReportItem:
    level: str  # "error" | "warning"
    code: str  # stable machine key, e.g. "missing_task_id"
    message: str
    sheet_row: int | None = None
    row_no: int | None = None  # the plan's own "Row #" column
    task_id: str | None = None


@dataclass
class ImportReport:
    """What happened in one import. Stored as JSON and shown in the UI."""

    source: str
    strict: bool = False
    ok: bool = True
    fatal: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    errors: list[ReportItem] = field(default_factory=list)
    warnings: list[ReportItem] = field(default_factory=list)
    quarantined: dict[str, str] = field(default_factory=dict)  # task_id -> reason
    extra_teams: dict[str, list[str]] = field(default_factory=dict)  # informational

    def error(self, code: str, message: str, row: RawRow | None = None, task_id: str | None = None) -> None:
        self.errors.append(_item("error", code, message, row, task_id))

    def warn(self, code: str, message: str, row: RawRow | None = None, task_id: str | None = None) -> None:
        self.warnings.append(_item("warning", code, message, row, task_id))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ImportReport:
        d = dict(d)
        d["errors"] = [ReportItem(**i) for i in d.get("errors", [])]
        d["warnings"] = [ReportItem(**i) for i in d.get("warnings", [])]
        return cls(**d)


def summary_items(report: ImportReport) -> list[ReportItem]:
    """Errors first, then warnings, about Parent Task ID / Completion Mode (Phase 12)."""
    return [i for i in report.errors + report.warnings if i.code in SUMMARY_CODES]


def _item(level: str, code: str, message: str, row: RawRow | None, task_id: str | None) -> ReportItem:
    return ReportItem(
        level=level,
        code=code,
        message=message,
        sheet_row=row.sheet_row if row else None,
        row_no=_as_int(row.get("row_no")) if row else None,
        task_id=task_id,
    )


@dataclass
class ParsedTask:
    task_id: str
    name: str
    sheet_row: int
    row_no: int | None = None
    section: str | None = None
    system: str | None = None
    phase: str | None = None
    assigned_to: str | None = None
    backup: str | None = None
    primary_email: str | None = None
    backup_email: str | None = None
    support_team_email: str | None = None
    predecessors: list[str] = field(default_factory=list)
    planned_start: datetime | None = None  # timezone-aware
    planned_end: datetime | None = None
    duration_minutes: int | None = None
    stream: str | None = None
    status: str = DEFAULT_STATUS
    percent_complete: float | None = None
    comments: str | None = None
    team: str | None = None
    extra_teams: list[str] = field(default_factory=list)
    plan: str | None = None
    critical: bool = False
    quarantined: bool = False
    quarantine_reason: str | None = None
    parent_id: str | None = None  # Phase 12: resolved parent Task ID (None = top level or bad link)
    completion_mode: str = MANUAL  # Auto | Manual
    review_status: str = REVIEWED_NO  # Phase 18: Yes | No; the review gate (task_repo.release_gates) reads it
    category: str | None = None  # Phase 18: the plan's free-text Category, information only
    end_derived: bool = False  # planned end = start + duration (no End Date cell)


@dataclass
class ImportResult:
    tasks: list[ParsedTask]
    deps: list[tuple[str, str]]  # (task_id, depends_on_task_id)
    people: list[PersonRow]
    support_teams: list[SupportTeamRow]
    report: ImportReport
    # feat-review-gate: the plan HAS a Reviewed column (the adapter creates a 'reviewed' key only for a column
    # it found). Saved as app_state plan_has_reviewed_column: no column = no review gate (old layouts).
    has_reviewed_column: bool = False


# --- small parsers ------------------------------------------------------------


def parse_duration(value: Any, day_hours: float) -> int | None:
    """'0.5h' / '1d' / '45m' -> minutes. A bare number is refused: hours or days?"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ValueError(f"duration {value!r} has no unit (use m, h or d)")
    m = _DURATION_RE.match(value.strip())
    if not m:
        raise ValueError(f"cannot read duration {value!r} (use e.g. 30m, 0.5h, 1.5d)")
    amount, unit = float(m.group(1)), m.group(2).lower()
    if unit.startswith("m"):
        minutes = amount
    elif unit.startswith("h"):
        minutes = amount * 60
    else:
        minutes = amount * day_hours * 60
    return round(minutes)


def split_predecessors(value: Any) -> list[str]:
    """'A, B;C' -> ['A', 'B', 'C'] (trimmed, empties and repeats dropped)."""
    if value is None:
        return []
    out: list[str] = []
    for part in re.split(r"[;,]", str(value)):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


def find_cycle_members(graph: dict[str, list[str]]) -> list[list[str]]:
    """Groups of tasks that depend on each other in a loop (Tarjan's SCC).

    WHY iterative: a recursive version could hit Python's recursion limit on a
    long dependency chain in a big plan. Edges to unknown ids are ignored here.
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    cycles: list[list[str]] = []
    counter = 0

    for root in graph:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, i = work.pop()
            if i == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            succs = [s for s in graph.get(node, []) if s in graph]
            if i < len(succs):
                work.append((node, i + 1))
                nxt = succs[i]
                if nxt not in index:
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            if low[node] == index[node]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                if len(comp) > 1 or node in graph.get(node, []):
                    cycles.append(sorted(comp))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return sorted(cycles)


def combine_datetime(date_value: Any, time_value: Any, tz: ZoneInfo) -> datetime | None:
    """Plan date + time cells -> aware datetime in the plan timezone.

    No date -> None. No time -> the date's own time (00:00 for a pure date).
    """
    if date_value is None or (isinstance(date_value, str) and not date_value.strip()):
        return None
    d, embedded = _to_date(date_value)
    t = embedded if time_value is None or time_value == "" else _to_time(time_value)
    return datetime.combine(d, t, tzinfo=tz)


def _to_date(value: Any) -> tuple[date, time]:
    if isinstance(value, datetime):
        return value.date(), value.time().replace(tzinfo=None)
    if isinstance(value, date):
        return value, time(0, 0)
    if isinstance(value, str):
        s = value.strip()
        for fmt in _DATE_FORMATS:
            try:
                return datetime.strptime(s, fmt).date(), time(0, 0)
            except ValueError:
                pass
        try:
            dt = datetime.fromisoformat(s)
            return dt.date(), dt.time().replace(tzinfo=None)
        except ValueError:
            pass
    raise ValueError(f"cannot read date {value!r}")


def _to_time(value: Any) -> time:
    if isinstance(value, datetime):
        return value.time().replace(tzinfo=None)
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, timedelta) and timedelta(0) <= value < timedelta(days=1):
        return (datetime.min + value).time()
    if isinstance(value, str):
        s = value.strip()
        for fmt in _TIME_FORMATS:
            try:
                return datetime.strptime(s, fmt).time()
            except ValueError:
                pass
    raise ValueError(f"cannot read time {value!r}")


def parse_percent(value: Any) -> float | None:
    """'40%' / 40 / 0.4 -> 40.0. Numbers <= 1 are Excel percent cells (0.4 = 40%)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"cannot read percent {value!r}")
    if isinstance(value, str):
        try:
            pct = float(value.strip().rstrip("%").strip())
        except ValueError as exc:
            raise ValueError(f"cannot read percent {value!r}") from exc
    elif isinstance(value, int | float):
        pct = float(value) * 100 if 0 <= value <= 1 else float(value)
    else:
        raise ValueError(f"cannot read percent {value!r}")
    if not 0 <= pct <= 100:
        raise ValueError(f"percent {value!r} outside 0..100")
    return pct


def parse_completion_mode(value: Any) -> str:
    """'Auto' / 'Manual' / blank (= Manual). Anything else is refused, never guessed as Auto."""
    s = _text(value)
    if s is None:
        return MANUAL
    for mode in (AUTO, MANUAL):
        if s.casefold() == mode.casefold():
            return mode
    raise ValueError(f"Completion Mode {s!r} is not Auto or Manual")


def parse_reviewed(value: Any) -> str:
    """Reviewed: Yes / Y / True / 1 -> Yes; No / N / False / 0 / blank -> No (trimmed, any case; Excel
    TRUE/FALSE and 1/0 cells too). Anything else is refused (the caller warns and uses No): never guessed
    as Yes. Only the review gate (task_repo.release_gates) reads the stored value."""
    if value is None or isinstance(value, bool):
        return REVIEWED_YES if value is True else REVIEWED_NO
    if isinstance(value, int | float):
        if value in (0, 1):
            return REVIEWED_YES if value == 1 else REVIEWED_NO
        raise ValueError(f"Reviewed {value!r} is not Yes or No")
    s = str(value).strip().casefold()
    if not s or s in _REVIEWED_NO:
        return REVIEWED_NO
    if s in _REVIEWED_YES:
        return REVIEWED_YES
    raise ValueError(f"Reviewed {str(value).strip()!r} is not Yes or No")


def parse_critical(value: Any) -> bool:
    """Critical (Y/N): blank = N. Anything unclear is refused, not guessed."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return False
    if isinstance(value, bool):
        return value
    s = str(value).strip().casefold()
    if s in {"y", "yes", "true", "1", "x"}:
        return True
    if s in {"n", "no", "false", "0"}:
        return False
    raise ValueError(f"Critical (Y/N) value {value!r} is not Y or N")


def _text(value: Any) -> str | None:
    """Cell -> trimmed text; numbers like 12.0 -> '12'."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    s = str(value).strip()
    return s or None


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _norm_name(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


# --- the build ----------------------------------------------------------------


def build_plan(data: PlanData, *, tz: ZoneInfo, day_hours: float, strict: bool) -> ImportResult:
    """Apply all FR-01 rules. Never raises on bad plan content: it reports it."""
    report = ImportReport(source=data.source, strict=strict)
    report.counts = dict.fromkeys(
        ("rows_read", "tasks", "headers", "invalid", "continuation_rows", "blank_rows",
         "dependencies", "quarantined", "people", "support_teams", "errors", "warnings"), 0)
    report.counts["rows_read"] = len(data.rows)

    if data.missing_required:
        return _fail(report, "Required column(s) missing: " + ", ".join(data.missing_required))

    for note in data.notes:
        report.warn("source_note", note)

    people = _validate_people(data.people, report)
    teams = _validate_support_teams(data.support_teams, report)
    people_by_name = {_norm_name(p.name): p.email for p in people if p.name}

    tasks, dup_seeds = _classify_rows(data.rows, report, tz, day_hours, people_by_name)
    _warn_duplicate_names(tasks, report)
    deps, unknown_seeds = _link_dependencies(tasks, report)
    cycle_seeds = _detect_cycles(tasks, deps, report)
    hier_seeds = _link_hierarchy(tasks, report)

    seeds = _merge_reasons(dup_seeds, unknown_seeds, cycle_seeds)
    if strict and seeds:
        return _fail(report, f"IMPORT_STRICT is on and {len(seeds)} task(s) have dependency problems "
                             "(unknown predecessor, cycle or duplicate Task ID); nothing imported")
    if strict and hier_seeds:
        return _fail(report, f"IMPORT_STRICT is on and {len(hier_seeds)} task(s) have parent problems "
                             "(unknown Parent Task ID, a task naming itself or a parent loop); nothing imported")
    seeds = _merge_reasons(seeds, hier_seeds)

    _quarantine(tasks, deps, seeds, report)

    report.counts.update(
        tasks=len(tasks), dependencies=len(deps), quarantined=len(report.quarantined),
        people=len(people), support_teams=len(teams),
    )
    _finish_counts(report)
    return ImportResult(tasks=tasks, deps=deps, people=people, support_teams=teams, report=report,
                        has_reviewed_column=any("reviewed" in r.values for r in data.rows))


def _fail(report: ImportReport, reason: str) -> ImportResult:
    report.ok = False
    report.fatal = reason
    report.quarantined = {}
    _finish_counts(report)
    return ImportResult(tasks=[], deps=[], people=[], support_teams=[], report=report)


def _finish_counts(report: ImportReport) -> None:
    report.counts["errors"] = len(report.errors)
    report.counts["warnings"] = len(report.warnings)


def _classify_rows(
    rows: list[RawRow],
    report: ImportReport,
    tz: ZoneInfo,
    day_hours: float,
    people_by_name: dict[str, str],
) -> tuple[list[ParsedTask], dict[str, str]]:
    tasks: list[ParsedTask] = []
    first_by_key: dict[str, ParsedTask] = {}
    dup_seeds: dict[str, str] = {}
    section: str | None = None
    last_task: ParsedTask | None = None
    c = report.counts

    for row in rows:
        task_id = _text(row.get("task_id"))
        name = _text(row.get("task_name"))
        has_task_data = any(_text(row.get(k)) for k in _TASK_DATA_KEYS)

        if task_id is None and all(_text(v) is None for k, v in row.values.items() if k != "row_no"):
            c["blank_rows"] += 1
            continue

        if task_id is None and name is None and not has_task_data and row.merge_continuation:
            c["continuation_rows"] += 1
            _attach_continuation(row, last_task, report)
            continue

        if task_id is None and not has_task_data:
            if name is None:
                c["blank_rows"] += 1
                report.warn("unlabelled_row", "Row has no Task ID and no label; ignored", row)
                continue
            c["headers"] += 1
            section = name
            if _text(row.get("duration")):
                report.warn("header_stray_duration",
                            f"Section header '{name}' has a Duration ({row.get('duration')}); ignored", row)
            continue

        if task_id is None:
            c["invalid"] += 1
            report.error("missing_task_id",
                         f"Row has task data but no Task ID; not imported (Task Name: '{name or ''}')", row)
            continue

        key = task_id.casefold()
        if key in first_by_key:
            first = first_by_key[key]
            c["invalid"] += 1
            report.error("duplicate_task_id",
                         f"Task ID '{task_id}' already used on sheet row {first.sheet_row}; this row is not "
                         f"imported and '{first.task_id}' is quarantined", row, task_id)
            dup_seeds[first.task_id] = f"duplicate Task ID (also on sheet row {row.sheet_row})"
            continue

        task = _parse_task(row, task_id, name, section, report, tz, day_hours, people_by_name)
        tasks.append(task)
        first_by_key[key] = task
        last_task = task
    return tasks, dup_seeds


def _attach_continuation(row: RawRow, task: ParsedTask | None, report: ImportReport) -> None:
    team = _text(row.get("team"))
    others = [KEY_TO_HEADER.get(k, k) for k, v in row.values.items()
              if k not in ("row_no", "team") and _text(v) is not None]
    if task is None:
        report.warn("orphan_continuation", "Merged continuation row has no task above it; ignored", row)
        return
    if others:
        report.warn("continuation_values_ignored",
                    f"Merged continuation row of {task.task_id}: values in {', '.join(others)} ignored",
                    row, task.task_id)
    if team and team != task.team and team not in task.extra_teams:
        task.extra_teams.append(team)
        report.extra_teams.setdefault(task.task_id, []).append(team)
        report.warn("extra_team",
                    f"{task.task_id} has an additional team '{team}' from a merged row "
                    "(informational, not used for emails)", row, task.task_id)


def _parse_task(
    row: RawRow,
    task_id: str,
    name: str | None,
    section: str | None,
    report: ImportReport,
    tz: ZoneInfo,
    day_hours: float,
    people_by_name: dict[str, str],
) -> ParsedTask:
    def warn(code: str, msg: str) -> None:
        report.warn(code, msg, row, task_id)

    if name is None:
        warn("missing_task_name", f"{task_id} has no Task Name")

    status = _text(row.get("status"))
    if status is None:
        status = DEFAULT_STATUS
        warn("blank_status", f"{task_id}: blank Status treated as '{DEFAULT_STATUS}'")

    duration = None
    try:
        duration = parse_duration(row.get("duration"), day_hours)
    except ValueError as exc:
        warn("bad_duration", f"{task_id}: {exc}")

    start = _read_dt(row, "start_date", "start_time", "start", tz, warn, task_id)
    end = _read_dt(row, "end_date", "end_time", "end", tz, warn, task_id)
    if start is None and not _text(row.get("start_date")):
        warn("missing_planned_start", f"{task_id} has no planned start")
    end_derived = False
    if end is None and start is not None and duration is not None:
        end = start + timedelta(minutes=duration)
        end_derived = True
    if start and end and end < start:
        warn("end_before_start", f"{task_id}: planned end {end:%Y-%m-%d %H:%M} is before start {start:%Y-%m-%d %H:%M}")

    assigned_to = _text(row.get("assigned_to"))
    backup = _text(row.get("backup"))
    primary_email = _email(row.get("primary_email"), "Primary Email", warn, task_id)
    if assigned_to and _EMAIL_RE.match(assigned_to):
        # Planners often type the address into Assigned To. Accept it, but say so.
        if primary_email:
            warn("assignee_is_email", f"{task_id}: Assigned To holds an email address ({assigned_to}); "
                                      f"the Primary Email column ({primary_email}) is used instead")
        else:
            primary_email = assigned_to.lower()
            warn("assignee_is_email", f"{task_id}: Assigned To holds an email address; used as Primary Email "
                                      f"({primary_email}). Prefer a name in Assigned To and the address in "
                                      "the Primary Email column")
    primary_email = primary_email or people_by_name.get(_norm_name(assigned_to))
    backup_email = _email(row.get("backup_email"), "Backup Email", warn, task_id) or people_by_name.get(_norm_name(backup))
    support_email = _email(row.get("support_team_email"), "Support Team Email", warn, task_id)
    if not assigned_to and not primary_email:
        warn("missing_assignee", f"{task_id} has no assignee")

    percent = None
    try:
        percent = parse_percent(row.get("percent_complete"))
    except ValueError as exc:
        warn("bad_percent", f"{task_id}: {exc}")

    critical = False
    try:
        critical = parse_critical(row.get("critical"))
    except ValueError as exc:
        warn("bad_critical", f"{task_id}: {exc}; treated as N")

    mode = MANUAL
    try:
        mode = parse_completion_mode(row.get("completion_mode"))
    except ValueError as exc:
        warn("bad_completion_mode", f"{task_id}: {exc}; treated as Manual")

    review = REVIEWED_NO
    try:
        review = parse_reviewed(row.get("reviewed"))
    except ValueError as exc:
        warn("bad_reviewed", f"{task_id}: {exc}; treated as No")

    if row.merged:
        warn("merged_cells", f"{task_id} uses merged cells across rows; values read from the top row")

    return ParsedTask(
        task_id=task_id,
        name=name or "",
        sheet_row=row.sheet_row,
        row_no=_as_int(row.get("row_no")),
        section=section,
        system=_text(row.get("system")),
        phase=_text(row.get("phase")),
        assigned_to=assigned_to,
        backup=backup,
        primary_email=primary_email,
        backup_email=backup_email,
        support_team_email=support_email,
        predecessors=split_predecessors(row.get("predecessors")),
        planned_start=start,
        planned_end=end,
        duration_minutes=duration,
        stream=_text(row.get("stream")),
        status=status,
        percent_complete=percent,
        comments=_text(row.get("comments")),
        team=_text(row.get("team")),
        plan=_text(row.get("plan")),
        critical=critical,
        parent_id=_text(row.get("parent_id")),
        completion_mode=mode,
        review_status=review,
        category=_text(row.get("category")),
        end_derived=end_derived,
    )


def _read_dt(row: RawRow, date_key: str, time_key: str, label: str, tz: ZoneInfo, warn, task_id: str) -> datetime | None:
    d, t = row.get(date_key), row.get(time_key)
    if d is None and t is not None:
        warn(f"{label}_time_without_date", f"{task_id}: {label} time given without a date; ignored")
        return None
    try:
        return combine_datetime(d, t, tz)
    except ValueError as exc:
        warn(f"bad_{label}", f"{task_id}: {exc}")
        return None


def _email(value: Any, column: str, warn, task_id: str) -> str | None:
    s = _text(value)
    if s is None:
        return None
    if not _EMAIL_RE.match(s):
        warn("bad_email", f"{task_id}: {column} '{s}' is not a valid email address; ignored")
        return None
    return s.lower()


def _validate_people(rows: list[PersonRow], report: ImportReport) -> list[PersonRow]:
    out: list[PersonRow] = []
    seen: set[str] = set()
    for p in rows:
        email = _text(p.email)
        if email is None:
            if any(_text(v) for v in (p.name, p.manager_email, p.level, p.role)):
                report.warn("person_missing_email", f"People sheet row {p.sheet_row} has no email; skipped")
            continue
        if not _EMAIL_RE.match(email):
            report.warn("bad_email", f"People sheet row {p.sheet_row}: '{email}' is not a valid email; skipped")
            continue
        email = email.lower()
        if email in seen:
            report.warn("duplicate_person", f"People sheet row {p.sheet_row}: {email} listed twice; first kept")
            continue
        seen.add(email)
        mgr = _text(p.manager_email)
        if mgr and not _EMAIL_RE.match(mgr):
            report.warn("bad_email", f"People sheet row {p.sheet_row}: manager email '{mgr}' invalid; ignored")
            mgr = None
        role, stream = _person_role(p, email, report)
        out.append(replace(p, email=email, name=_text(p.name), manager_email=mgr.lower() if mgr else None,
                           level=_text(p.level), role=role, stream=stream))
    return out


def _person_role(p: PersonRow, email: str, report: ImportReport) -> tuple[str | None, str | None]:
    """Canonical role (FR-11 escalation contacts) and the stream of a Workstream Lead.

    WHY warn instead of guessing: an unknown role text never makes someone an escalation
    contact, and a Workstream Lead without a stream cannot be matched to any task.
    """
    raw, stream = _text(p.role), _text(p.stream)
    if raw is None:
        return None, stream
    role = next((r.value for r in Role if r.value.casefold() == " ".join(raw.split()).casefold()), None)
    if role is None:
        report.warn("unknown_role", f"People sheet row {p.sheet_row}: role '{raw}' is not one of "
                    f"{', '.join(r.value for r in Role)}; {email} gets no escalations")
        return raw, stream
    if role == Role.WORKSTREAM_LEAD and stream is None:
        report.warn("lead_without_stream", f"People sheet row {p.sheet_row}: Workstream Lead {email} has no "
                    "stream; they get no escalations")
    return role, stream


def _validate_support_teams(rows: list[SupportTeamRow], report: ImportReport) -> list[SupportTeamRow]:
    out: list[SupportTeamRow] = []
    seen: set[str] = set()
    for s in rows:
        key, email = _text(s.key), _text(s.email)
        if key is None and email is None:
            continue
        if key is None or email is None or not _EMAIL_RE.match(email):
            report.warn("support_team_incomplete",
                        f"SupportTeams sheet row {s.sheet_row} needs a key and a valid email; skipped")
            continue
        if key.casefold() in seen:
            report.warn("duplicate_support_team", f"SupportTeams sheet row {s.sheet_row}: key '{key}' repeated; first kept")
            continue
        seen.add(key.casefold())
        out.append(replace(s, key=key, email=email.lower()))
    return out


def _warn_duplicate_names(tasks: list[ParsedTask], report: ImportReport) -> None:
    groups: dict[str, list[ParsedTask]] = defaultdict(list)
    for t in tasks:
        if t.name:
            groups[_norm_name(t.name)].append(t)
    for group in groups.values():
        if len(group) > 1:
            ids = ", ".join(t.task_id for t in group)
            report.warnings.append(ReportItem(
                level="warning", code="duplicate_task_name",
                message=f"Task name '{group[0].name}' is used by {len(group)} tasks: {ids}",
                sheet_row=group[0].sheet_row, row_no=group[0].row_no, task_id=group[0].task_id))


def _link_dependencies(tasks: list[ParsedTask], report: ImportReport) -> tuple[list[tuple[str, str]], dict[str, str]]:
    ids = {t.task_id for t in tasks}
    by_fold: dict[str, str] = {t.task_id.casefold(): t.task_id for t in tasks}
    deps: list[tuple[str, str]] = []
    seeds: dict[str, str] = {}
    for t in tasks:
        resolved: list[str] = []
        unknown: list[str] = []
        for p in t.predecessors:
            if p in ids:
                resolved.append(p)
            elif p.casefold() in by_fold:
                real = by_fold[p.casefold()]
                resolved.append(real)
                report.warnings.append(ReportItem("warning", "predecessor_case_mismatch",
                    f"{t.task_id}: predecessor '{p}' matched '{real}' ignoring case", t.sheet_row, t.row_no, t.task_id))
            else:
                unknown.append(p)
        for r in dict.fromkeys(resolved):
            deps.append((t.task_id, r))
        if unknown:
            msg = "unknown predecessor(s): " + ", ".join(unknown)
            seeds[t.task_id] = msg
            report.errors.append(ReportItem("error", "unknown_predecessor", f"{t.task_id}: {msg}",
                                            t.sheet_row, t.row_no, t.task_id))
    return deps, seeds


def _detect_cycles(tasks: list[ParsedTask], deps: list[tuple[str, str]], report: ImportReport) -> dict[str, str]:
    graph: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for task_id, dep in deps:
        graph[task_id].append(dep)
    seeds: dict[str, str] = {}
    by_id = {t.task_id: t for t in tasks}
    for members in find_cycle_members(graph):
        loop = " -> ".join(members)
        first = by_id[members[0]]
        report.errors.append(ReportItem("error", "dependency_cycle",
            f"Dependency cycle between: {loop}", first.sheet_row, first.row_no, first.task_id))
        for m in members:
            seeds[m] = f"dependency cycle ({loop})"
    return seeds


def _link_hierarchy(tasks: list[ParsedTask], report: ImportReport) -> dict[str, str]:
    """Resolve Parent Task ID links (Phase 12). Returns quarantine seeds {task_id: reason}.

    WHY quarantine: a wrong parent link means the planner's grouping is unclear, and an Auto
    summary task would complete on the wrong evidence. No action on ambiguity (golden rule 2).
    Bad links are cleared (parent_id=None) so no code ever follows them.
    """
    by_id = {t.task_id: t for t in tasks}
    by_fold = {t.task_id.casefold(): t.task_id for t in tasks}
    seeds: dict[str, str] = {}

    def err(code: str, t: ParsedTask, msg: str) -> None:
        report.errors.append(ReportItem("error", code, msg, t.sheet_row, t.row_no, t.task_id))

    for t in tasks:
        raw = t.parent_id
        if raw is None:
            continue
        if raw.casefold() == t.task_id.casefold():
            err("parent_self", t, f"{t.task_id} names itself as its Parent Task ID")
            seeds[t.task_id], t.parent_id = "names itself as its parent", None
        elif raw in by_id:
            continue
        elif raw.casefold() in by_fold:
            t.parent_id = by_fold[raw.casefold()]
            report.warnings.append(ReportItem("warning", "parent_case_mismatch",
                f"{t.task_id}: Parent Task ID '{raw}' matched '{t.parent_id}' ignoring case",
                t.sheet_row, t.row_no, t.task_id))
        else:
            err("unknown_parent", t, f"{t.task_id}: unknown Parent Task ID '{raw}'")
            seeds[t.task_id], t.parent_id = f"unknown Parent Task ID '{raw}'", None

    graph = {t.task_id: [t.parent_id] if t.parent_id else [] for t in tasks}
    for members in find_cycle_members(graph):
        loop = " -> ".join(members)
        first = by_id[members[0]]
        err("parent_cycle", first, f"Parent Task ID loop between: {loop}")
        for m in members:
            seeds[m] = _merge_reasons(seeds, {m: f"parent loop ({loop})"})[m]
            by_id[m].parent_id = None

    children: dict[str, list[ParsedTask]] = defaultdict(list)
    for t in tasks:
        if t.parent_id:
            children[t.parent_id].append(t)
    for t in tasks:
        kids = children.get(t.task_id, [])
        if t.completion_mode == AUTO and not kids:
            _twarn(report, "auto_without_children", t, f"{t.task_id}: Completion Mode is Auto but no task names it as "
                   "its parent; it is handled as an ordinary (Manual) task")
        elif kids and t.completion_mode == MANUAL:
            _twarn(report, "summary_manual", t, f"{t.task_id} groups {len(kids)} task(s) with Completion Mode Manual "
                   "(info): it is an ordinary task that a person completes")
    for t in _bottom_up(tasks, children):
        if t.completion_mode == AUTO and children.get(t.task_id):
            _shape_auto_summary(t, children[t.task_id], report)
    return seeds


def _bottom_up(tasks: list[ParsedTask], children: dict[str, list[ParsedTask]]) -> list[ParsedTask]:
    """Tasks ordered so every child comes before its parent (nested summaries derive inner first)."""
    out: list[ParsedTask] = []
    done: set[str] = set()
    for root in tasks:
        stack = [(root, False)]
        while stack:
            t, expanded = stack.pop()
            if t.task_id in done:
                continue
            if expanded:
                done.add(t.task_id)
                out.append(t)
                continue
            stack.append((t, True))
            stack.extend((c, False) for c in reversed(children.get(t.task_id, [])) if c.task_id not in done)
    return out


def _shape_auto_summary(t: ParsedTask, kids: list[ParsedTask], report: ImportReport) -> None:
    """An Auto summary task has no work of its own: drop its duration, derive missing dates."""
    if t.predecessors:
        _twarn(report, "summary_predecessors_not_inherited", t,
               f"{t.task_id}: predecessors of an Auto summary task are NOT inherited by its children; "
               "put them on the child rows if the children must wait")
    if t.duration_minutes is not None:
        _twarn(report, "summary_duration_ignored", t, f"{t.task_id}: Duration of an Auto summary task is ignored "
               "(its span comes from its children)")
        t.duration_minutes = None
        if t.end_derived:
            t.planned_end, t.end_derived = None, False
    if t.planned_start is None and all(k.planned_start for k in kids):
        t.planned_start = min(k.planned_start for k in kids)
        report.warnings[:] = [w for w in report.warnings
                              if not (w.code == "missing_planned_start" and w.task_id == t.task_id)]
    if t.planned_end is None and all(k.planned_end for k in kids):
        t.planned_end = max(k.planned_end for k in kids)


def _twarn(report: ImportReport, code: str, t: ParsedTask, message: str) -> None:
    report.warnings.append(ReportItem("warning", code, message, t.sheet_row, t.row_no, t.task_id))


def _merge_reasons(*sources: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for src in sources:
        for task_id, reason in src.items():
            out[task_id] = f"{out[task_id]}; {reason}" if task_id in out else reason
    return out


def _quarantine(tasks: list[ParsedTask], deps: list[tuple[str, str]], seeds: dict[str, str], report: ImportReport) -> None:
    """Mark seeds and every task downstream of them (they could never safely start)."""
    by_id = {t.task_id: t for t in tasks}
    dependents: dict[str, list[str]] = defaultdict(list)
    for task_id, dep in deps:
        dependents[dep].append(task_id)

    reasons: dict[str, str] = dict(seeds)
    queue = deque(t.task_id for t in tasks if t.task_id in seeds)  # plan order, deterministic
    while queue:
        cur = queue.popleft()
        for nxt in dependents.get(cur, []):
            if nxt not in reasons:
                reasons[nxt] = f"depends on quarantined task {cur}"
                queue.append(nxt)

    for t in tasks:
        if t.task_id in reasons:
            t.quarantined = True
            t.quarantine_reason = reasons[t.task_id]
            report.quarantined[t.task_id] = reasons[t.task_id]
            if t.task_id not in seeds:
                report.errors.append(ReportItem("error", "quarantined_dependent",
                    f"{t.task_id} quarantined: {reasons[t.task_id]}", t.sheet_row, t.row_no, t.task_id))
