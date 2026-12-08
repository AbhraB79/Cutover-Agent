"""Phase 12: a plan WITHOUT the two summary columns must import exactly as before.

tests/fixtures/old_layout_import.json was captured with the Phase 11 code (before the
"Parent Task ID" / "Completion Mode" columns existed). This test rebuilds the same
generated plan and compares every field that existed then: the parsed tasks, the
dependencies, the whole report, the stored task rows and the audit events. New fields
must hold their neutral defaults (no parent, Manual; Phase 18: Reviewed No, no Category).

Regenerate ONLY if an intended change to the old layout is approved:
    python tests/test_plan_layout_snapshot.py  (inside the test image)
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine.plan_import import build_plan
from cutover.engine.plan_store import run_import

from plan_helpers import FixedClock, write_plan

FIXTURE = Path(__file__).parent / "fixtures" / "old_layout_import.json"
TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 1, 10, 8, 0, tzinfo=TZ)
_TASK_COLS = ("task_id", "name", "sheet_row", "row_no", "section", "system", "phase", "assigned_to", "backup",
              "primary_email", "backup_email", "support_team_email", "predecessors_raw", "planned_start_utc",
              "planned_end_utc", "duration_min", "stream", "team", "extra_teams", "plan", "critical", "quarantined",
              "quarantine_reason", "removed", "status", "percent_complete", "comments", "actual_end_utc",
              "actual_start_utc", "ready_notified_sim_utc", "followup_episode")


def _row(tid, name, preds=None, **kw):  # noqa: ANN001, ANN003, ANN202
    r = {"Task ID": tid, "Task Name": name, "System Details": "S4", "Cutover Phase": "Go-Live",
         "Predecessors": preds, "Duration": "1h", "Status": "Not Started", "Stream": "Finance",
         "Assigned To": "Ann", "Primary Email": "ann@example.com"}
    r.update(kw)
    return r


def old_layout_rows() -> list[dict]:
    """A plan in the Phase 11 layout covering headers, dates, deps, errors and warnings."""
    return [
        {"Task Name": "Pre-cutover"},  # section header
        _row("T-1", "Lock users", **{"Start Date": "2026-01-10", "Start Time": "06:00", "Critical (Y/N)": "Y"}),
        _row("T-2", "Backup", "T-1", Duration="0.5h", Backup="Bob", **{"Backup Email": "bob@example.com"}),
        _row("T-3", "Load data", "T-1, T-2", Duration="1.5d", Status="In Progress", **{"% Complete": 0.4}),
        {"Task Name": "Go-live", "Duration": "1d"},  # header with a stray duration
        _row("T-4", "Reconcile", "T-3;T-9"),  # unknown predecessor -> quarantined
        _row("T-5", "Loop A", "T-6"),
        _row("T-6", "Loop B", "T-5"),  # cycle
        _row("T-7", "After loop", "T-5", Duration="45"),  # bad duration (no unit)
        _row("T-8", "Release", "T-3", **{"Assigned To": "carl@example.com", "Primary Email": None,
                                          "Critical (Y/N)": "maybe"}),
        _row("T-2", "Duplicate", None),  # duplicate id
        {"Task Name": "Orphan data", "System Details": "S4"},  # task data without id
        _row("T-10", "Sign-off", "t-8", Status=None, **{"End Date": "2026-01-12", "End Time": "18:00"}),
    ]


def _plain(value):  # noqa: ANN001, ANN202
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def capture(tmp_path: Path) -> dict:
    """Everything an import of the old-layout plan produces, as plain JSON values."""
    path = write_plan(tmp_path / "old.xlsx", old_layout_rows(),
                      people=[{"email": "ann@example.com", "name": "Ann"}])
    source = ExcelPlanSource(path)
    result = build_plan(source.load_tasks(), tz=TZ, day_hours=24, strict=False)
    engine = make_engine(f"sqlite:///{tmp_path / 'snap.db'}")
    init_db(engine)
    settings = Settings(timezone="Asia/Kolkata")
    run_import(engine, source, settings, FixedClock(NOW), actor="test")
    run_import(engine, source, settings, FixedClock(NOW), actor="test")  # re-import: no changes
    with Session(engine) as s:
        tasks = list(s.scalars(select(Task).order_by(Task.task_id)))
        rows = [{c: _plain(getattr(t, c)) for c in _TASK_COLS} for t in tasks]
        neutral = [{"review_status": t.review_status, "category": t.category} for t in tasks]  # Phase 18
        events = [{"type": e.event_type, "entity": e.entity_id, "before": e.before_json, "after": e.after_json,
                   "reason": e.reason} for e in s.scalars(select(Event).order_by(Event.id))]
    engine.dispose()
    return {"tasks": [_plain(asdict(t)) for t in result.tasks], "deps": [list(d) for d in result.deps],
            "report": _plain(result.report.to_dict()), "db_tasks": rows, "events": events, "db_neutral": neutral}


def test_old_layout_imports_exactly_as_before(tmp_path: Path) -> None:
    expected = json.loads(FIXTURE.read_text())
    got = capture(tmp_path)
    for i, (old, new) in enumerate(zip(expected["tasks"], got["tasks"], strict=True)):
        assert {k: new[k] for k in old} == old, f"parsed task #{i} changed"
        assert new.get("parent_id") is None and new.get("completion_mode", "Manual") == "Manual"
        assert new["review_status"] == "No" and new["category"] is None  # Phase 18 neutral defaults
    assert got["deps"] == expected["deps"]
    assert got["report"] == expected["report"]
    assert got["db_tasks"] == expected["db_tasks"]
    assert got["db_neutral"] == [{"review_status": "No", "category": None}] * len(got["db_tasks"])
    assert [e["type"] for e in got["events"]] == [e["type"] for e in expected["events"]]
    for old, new in zip(expected["events"], got["events"], strict=True):
        assert new["entity"] == old["entity"] and new["reason"] == old["reason"]
        for side in ("before", "after"):  # new plan fields may be added to task_created payloads only
            o, n = json.loads(old[side] or "null"), json.loads(new[side] or "null")
            if isinstance(o, dict) and isinstance(n, dict):
                assert {k: n.get(k) for k in o} == o
                assert set(n) - set(o) <= {"parent_id", "completion_mode", "review_status", "category"}
                assert n.get("review_status", "No") == "No" and n.get("category") is None  # Phase 18
            else:
                assert n == o


if __name__ == "__main__":  # regenerate (approved layout changes only)
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        FIXTURE.write_text(json.dumps(capture(Path(d)), indent=1, sort_keys=True) + "\n")
    print(f"wrote {FIXTURE}")
