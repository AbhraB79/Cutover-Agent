"""v0.24 plan-source contract: fixed import scenarios + a normalised database snapshot.

WHY: 1b puts a fetch layer (adapters/plan_fetch.py) in front of the importer. The rule is that
nothing may change: the same plan must give the same tasks, dependencies, Reviewed values, app_state
and audit events. tests/fixtures/plan_import_golden.json was written by this module on the
UNMODIFIED v0.23 code (`python tests/plan_contract.py --write`, run in the Docker image from /app);
tests/test_plan_import_golden.py proves the old path still matches it, and
tests/test_plan_source_contract.py runs the same scenarios through the new interface.

An "importer" is a callable (engine, settings, clock, path, actor) -> None that reads the plan at
path into the database. A "watcher" is a callable (engine, settings, clock, path) -> result.
Snapshots drop only real wall-clock columns (created/updated/real_utc), never data.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import openpyxl
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parent))  # run as a script: find plan_helpers

from cutover.config import Settings  # noqa: E402
from cutover.db import AppState, Event, Person, PlanImport, SupportTeam, Task, TaskDep, init_db, make_engine  # noqa: E402
from plan_helpers import SAMPLE_PLAN, FixedClock, write_plan  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "plan_import_golden.json"
PLAN_NAME = "cutover_plan.xlsx"  # the file name in force (report.source / event entity_id)
CLOCK_AT = datetime(2026, 12, 5, 2, 30, tzinfo=UTC)
ACTOR = "test:contract"
REAL_TIME_COLUMNS = {"created_utc", "updated_utc", "real_utc", "id"}
APP_STATE_KEYS = ("plan_has_reviewed_column", "plan_file_seen")

Importer = Callable[[Engine, Settings, Any, Path, str], None]
Watcher = Callable[[Engine, Settings, Any, Path], Any]


def contract_settings() -> Settings:
    return Settings(database_url="sqlite://")


def _plain(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _rows(s: Session, model, order) -> list[dict]:  # noqa: ANN001
    cols = [c.name for c in model.__table__.columns if c.name not in REAL_TIME_COLUMNS]
    return [{c: _plain(getattr(r, c)) for c in cols} for r in s.scalars(select(model).order_by(*order))]


def snapshot(engine: Engine) -> dict:
    """Everything an import writes, in a stable order, as plain JSON values."""
    with Session(engine) as s:
        imports = _rows(s, PlanImport, [PlanImport.id])
        for imp in imports:
            imp["report_json"] = json.loads(imp["report_json"])
        events = _rows(s, Event, [Event.id])
        for ev in events:
            for k in ("before_json", "after_json"):
                ev[k] = json.loads(ev[k]) if ev[k] else ev[k]
        return {
            "tasks": _rows(s, Task, [Task.task_id]),
            "task_deps": _rows(s, TaskDep, [TaskDep.task_id, TaskDep.depends_on]),
            "people": _rows(s, Person, [Person.email]),
            "support_teams": _rows(s, SupportTeam, [SupportTeam.key]),
            "app_state": {k: (row.value if (row := s.get(AppState, k)) else None) for k in APP_STATE_KEYS},
            "plan_imports": imports,
            "events": events,
        }


def _fresh(tmp: Path, name: str) -> Engine:
    engine = make_engine(f"sqlite:///{tmp / f'{name}.sqlite'}")
    init_db(engine)
    return engine


def _age(path: Path, seconds: int = 120) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


# --- plan files -------------------------------------------------------------------------------------


def sample_plan(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / PLAN_NAME
    shutil.copyfile(SAMPLE_PLAN, dst)
    return dst


def extended_plan(folder: Path) -> Path:
    """The sample plus every optional column (Reviewed, Category, Parent Task ID, Completion Mode) and a
    People sheet: proves the Phase 12/18 values and plan_has_reviewed_column travel unchanged."""
    path = sample_plan(folder)
    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    first = ws.max_column + 1
    for i, h in enumerate(("Reviewed", "Category", "Parent Task ID", "Completion Mode")):
        ws.cell(row=1, column=first + i).value = h
    reviewed = ("Yes", "No", "y", "maybe", None)
    ids = []
    for r in range(2, ws.max_row + 1):
        tid = ws.cell(row=r, column=2).value
        if not tid:
            continue
        ids.append(tid)
        ws.cell(row=r, column=first).value = reviewed[len(ids) % len(reviewed)]
        ws.cell(row=r, column=first + 1).value = ("Technical", "Business", None)[len(ids) % 3]
    if len(ids) > 3:  # one small summary group
        rows = {ws.cell(row=r, column=2).value: r for r in range(2, ws.max_row + 1)}
        ws.cell(row=rows[ids[0]], column=first + 3).value = "Auto"
        for child in ids[1:3]:
            ws.cell(row=rows[child], column=first + 2).value = ids[0]
    ps = wb.create_sheet("People")
    ps.append(["email", "name", "manager_email", "level", "role", "stream"])
    ps.append(["cm@example.com", "C Manager", None, None, "Cutover Manager", None])
    ps.append(["lead@example.com", "W Lead", "cm@example.com", None, "Workstream Lead", "PMO"])
    wb.save(path)
    return path


def bad_header_plan(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    headers = ["Task ID", "Task Name", "System Details", "Cutover Phase"]  # no Predecessors: fatal
    return write_plan(folder / PLAN_NAME, [{"Task ID": "A", "Task Name": "a"}], headers=headers)


def edited_sample(path: Path) -> None:
    """In place: rename one task, delete another row, add a new task (a planner's edit)."""
    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    id_rows = [r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=2).value]
    predecessor = ws.cell(row=id_rows[1], column=2).value
    ws.cell(row=id_rows[0], column=3).value = "Renamed by the planner"
    ws.delete_rows(id_rows[-1])
    ws.append([999, "TS-NEW-001", "A new task", "PNE/PEE", "Tech Cutover", None, None, predecessor,
               None, None, None, None, "1h", "PMO", "Not Started"])
    wb.save(path)


# --- scenarios ----------------------------------------------------------------------------------------


def scenario_sample(tmp: Path, importer: Importer) -> dict:
    engine = _fresh(tmp, "sample")
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), sample_plan(tmp / "sample"), ACTOR)
    return snapshot(engine)


def scenario_extended(tmp: Path, importer: Importer) -> dict:
    engine = _fresh(tmp, "extended")
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), extended_plan(tmp / "extended"), ACTOR)
    return snapshot(engine)


def scenario_bad_headers(tmp: Path, importer: Importer) -> dict:
    engine = _fresh(tmp, "bad")
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), sample_plan(tmp / "bad_first"), ACTOR)
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), bad_header_plan(tmp / "bad"), ACTOR)
    return snapshot(engine)  # the good plan stays in force: only a failed report + event were added


def scenario_reimport(tmp: Path, importer: Importer) -> dict:
    engine = _fresh(tmp, "reimport")
    path = sample_plan(tmp / "reimport")
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), path, ACTOR)
    edited_sample(path)
    importer(engine, contract_settings(), FixedClock(CLOCK_AT), path, ACTOR)
    return snapshot(engine)


def scenario_watch(tmp: Path, watcher: Watcher) -> dict:
    """The agent's plan_reload step on the (byte-stable) sample: first sight imports, the same file
    again does nothing. The sha256 in the event and app_state is the sample's own."""
    engine = _fresh(tmp, "watch")
    path = sample_plan(tmp / "watch")
    _age(path)
    results = [watcher(engine, contract_settings(), FixedClock(CLOCK_AT), path) for _ in range(2)]
    return {"results": results, **snapshot(engine)}


IMPORT_SCENARIOS = {"sample": scenario_sample, "extended": scenario_extended,
                    "bad_headers": scenario_bad_headers, "reimport": scenario_reimport}


def old_importer(engine: Engine, settings: Settings, clock: Any, path: Path, actor: str) -> None:
    """Today's path, exactly as the Plan page / Test lab call it."""
    from cutover.adapters.plan_excel import make_plan_source
    from cutover.engine.plan_store import run_import

    run_import(engine, make_plan_source(settings, path), settings, clock, actor=actor)


def old_watcher(engine: Engine, settings: Settings, clock: Any, path: Path) -> Any:
    from cutover.engine.plan_watch import check_plan_file

    return check_plan_file(engine, settings, clock, path)


def run_all(tmp: Path, importer: Importer, watcher: Watcher) -> dict:
    out = {name: fn(tmp / name, importer) for name, fn in IMPORT_SCENARIOS.items()}
    out["watch"] = scenario_watch(tmp / "watch", watcher)
    return out


if __name__ == "__main__":  # pragma: no cover - writes the golden file (v0.23 code only)
    import tempfile

    if "--write" not in sys.argv:
        raise SystemExit("usage: python tests/plan_contract.py --write")
    with tempfile.TemporaryDirectory() as d:
        data = run_all(Path(d), old_importer, old_watcher)
    GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {GOLDEN.name}: " + ", ".join(f"{k}={len(v['tasks'])} tasks" for k, v in data.items()))
