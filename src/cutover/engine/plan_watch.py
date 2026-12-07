"""Plan reload (Phase 9, M4): re-import the Excel plan when the file changes.

Each tick the agent hashes the plan file (sha256). A new hash is imported with the normal
rules (engine.plan_store.run_import: plan-owned fields refresh, runtime status stays in the
DB, problems quarantine or - with IMPORT_STRICT - fail the whole import).

WHY wait until the file is STABLE_SECONDS old: Excel / a copy tool writes in several
steps; reading a half-written workbook would only produce a confusing failed import.
WHY remember our own write-backs (remember_own_write): the agent writes status back to
the plan (engine.plan_sync); that must not trigger a re-import of itself.
A failed import is recorded ONCE per file version; the previous plan stays in force.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import make_plan_source
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import get_state, record_event, set_state, to_naive_utc
from cutover.redact import safe_error

log = logging.getLogger("cutover.plan_watch")
STATE_KEY = "plan_file_seen"
STABLE_SECONDS = 10
ACTOR = "agent:plan_reload"


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def remember_own_write(engine: Engine, path: Path) -> None:
    """Called after the agent / UI wrote the plan file itself: not a user change."""
    try:
        digest = file_digest(path)
    except OSError:
        return
    with Session(engine) as s, s.begin():
        set_state(s, STATE_KEY, json.dumps({"sha256": digest, "result": "own_write"}))


def check_plan_file(engine: Engine, settings: Settings, clock: Clock, path: Path | None = None,
                    now_real: float | None = None) -> str | None:
    """Re-import if the plan file changed. Returns 'imported' | 'failed' | None (nothing to do)."""
    path = Path(path or settings.plan_path)
    if not path.exists():
        return None  # the Status / Plan pages show a missing file; nothing to reload
    if (now_real or time.time()) - path.stat().st_mtime < STABLE_SECONDS:
        return None  # still being written
    digest = file_digest(path)
    with Session(engine) as s:
        seen = json.loads(get_state(s, STATE_KEY) or "{}")
    if seen.get("sha256") == digest:
        return None
    sim = to_naive_utc(clock.now())
    try:
        report = run_import_safe(engine, path, settings, clock)
        ok, why = report.ok, report.fatal
    except Exception as exc:  # noqa: BLE001 - unreadable file: keep the old plan, report once
        ok, why = False, safe_error(exc)
    with Session(engine) as s, s.begin():
        set_state(s, STATE_KEY, json.dumps({"sha256": digest, "result": "imported" if ok else "failed"}))
        record_event(s, actor=ACTOR, event_type="plan_reloaded" if ok else "plan_reload_failed", sim_utc=sim,
                     entity_type="plan", entity_id=path.name, after={"sha256": digest[:12]},
                     reason="plan file changed" if ok else f"plan file changed but not imported: {why}")
    log.log(logging.INFO if ok else logging.WARNING, "plan reload", extra={"fields": {
        "event": "plan_reloaded" if ok else "plan_reload_failed", "file": path.name, "sha256": digest[:12]}})
    return "imported" if ok else "failed"


def run_import_safe(engine: Engine, path: Path, settings: Settings, clock: Clock):  # noqa: ANN201
    from cutover.engine.plan_store import run_import  # local: plan_store imports many engine modules

    return run_import(engine, make_plan_source(settings, path), settings, clock, actor=ACTOR)
