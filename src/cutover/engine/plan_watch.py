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

from datetime import UTC

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import make_plan_source
from cutover.adapters.plan_fetch import LocalFileSource, PlanFetcher, PlanLocationError, PlanSourceError, PlanStat
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import Task, get_state, record_event, set_state, to_naive_utc
from cutover.engine.plan_location import UNRESOLVED_NAME, last_read, make_plan_fetcher, poll_seconds, record_read
from cutover.engine.plan_writeback import is_own_write, record_external_change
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
                    now_real: float | None = None, *, fetcher: PlanFetcher | None = None) -> str | None:
    """Re-import if the plan file changed. Returns 'imported' | 'failed' | None (nothing to do).

    v0.24: the file is reached through a PlanFetcher (default: LocalFileSource on path / PLAN_PATH, i.e.
    exactly the pre-v0.24 behaviour: same stable-time rule, same sha256, same state, same events).
    Each outcome is also kept as the "last read" (engine/plan_location.record_read) for the Admin and
    Status pages; a missing or refused file only updates that, the plan in force stays as it is.
    """
    fetcher = fetcher or LocalFileSource(Path(path or settings.plan_path))
    if getattr(fetcher, "path", None) is not None and fetcher.path.name == UNRESOLVED_NAME:
        return None  # the plan location could not be read this tick (fail closed): try again next tick
    try:
        st = fetcher.stat()
    except (PlanLocationError, PlanSourceError) as exc:  # refused location / remote source not reachable
        _record(engine, fetcher, None, ok=False, error=str(exc))
        return None
    if st is None:
        _record(engine, fetcher, None, ok=False, error=NOT_FOUND)
        return None  # the Status / Plan pages show a missing file; nothing to reload
    if not fetcher.version_reliable and st.modified_utc is not None \
            and (now_real or time.time()) - _epoch(st.modified_utc) < STABLE_SECONDS:
        return None  # a local file still being written (a versioned remote file is never half-saved)
    with Session(engine) as s:
        seen = json.loads(get_state(s, STATE_KEY) or "{}")
    if fetcher.version_reliable and seen.get("version") == st.version:
        return None  # an etag source (1c): unchanged, not even downloaded
    if fetcher.version_reliable and seen.get("version") and _own_write(engine, st):
        with Session(engine) as s, s.begin():  # v0.26: the agent's own write-back: never re-imported
            set_state(s, STATE_KEY, json.dumps({**seen, "version": st.version, "result": "own_write",
                                                **({"etag": st.etag} if st.etag is not None else {})}))
        return None
    try:
        fetched = fetcher.fetch()
        digest = fetched.sha256()
    except FileNotFoundError:
        return None  # removed between stat and read: next tick
    except PlanSourceError as exc:  # v0.26: a remote read failed (safe words); the plan in force stays
        _record(engine, fetcher, st, ok=False, error=str(exc))
        return None
    except OSError as exc:  # locked / unreadable: show it, keep the plan in force, the step reports it
        _record(engine, fetcher, st, ok=False, error=safe_error(exc))
        raise
    if seen.get("sha256") == digest:
        source = getattr(fetcher, "file_url", None)
        if fetcher.version_reliable and (seen.get("version") != fetched.stat.version
                                         or (source and seen.get("source") != source)):
            new = {**seen, "version": fetched.stat.version}  # same bytes, new tag / location: remember them,
            if fetched.stat.etag is not None:  # never download again, and later changes compare against them
                new["etag"] = fetched.stat.etag
            if source:
                new["source"] = source
            with Session(engine) as s, s.begin():
                set_state(s, STATE_KEY, json.dumps(new))
        _refresh_unchanged(engine, fetcher, st, ok=seen.get("result") != "failed")
        return None
    sim = to_naive_utc(clock.now())
    tasks = None
    try:
        with fetched.local_path() as local:
            report = run_import_safe(engine, local, settings, clock)
        ok, why = report.ok, report.fatal
        tasks = report.counts.get("tasks") if ok else None
    except Exception as exc:  # noqa: BLE001 - unreadable file: keep the old plan, report once
        ok, why = False, safe_error(exc)
    state = {"sha256": digest, "result": "imported" if ok else "failed"}
    # v0.26: a new version of the SAME remote location that is neither imported nor our own clean write
    external = bool(fetcher.version_reliable and seen.get("version")
                    and seen.get("source") == getattr(fetcher, "file_url", None))
    if fetcher.version_reliable:
        state["version"] = fetched.stat.version
        if fetched.stat.etag is not None:
            state["etag"] = fetched.stat.etag
        if getattr(fetcher, "file_url", None):
            state["source"] = fetcher.file_url  # v0.26: the first read of a new location is a normal import
    with Session(engine) as s, s.begin():
        set_state(s, STATE_KEY, json.dumps(state))
        record_event(s, actor=ACTOR, event_type="plan_reloaded" if ok else "plan_reload_failed", sim_utc=sim,
                     entity_type="plan", entity_id=fetched.label,
                     after={"sha256": digest[:12], **fetched.stat.audit_fields()},  # v0.26: + file version
                     reason="plan file changed" if ok else f"plan file changed but not imported: {why}")
        record_read(s, source_type=fetcher.source_type, stat=st, label=fetched.label, ok=ok,
                    error=None if ok else why, tasks=tasks)
        if external:
            record_external_change(s, settings, clock, label=fetched.label, old=seen, stat=fetched.stat, imported=ok)
    log.log(logging.INFO if ok else logging.WARNING, "plan reload", extra={"fields": {
        "event": "plan_reloaded" if ok else "plan_reload_failed", "file": fetched.label, "sha256": digest[:12]}})
    return "imported" if ok else "failed"


NOT_FOUND = "file not found"


def _own_write(engine: Engine, st: PlanStat) -> bool:
    with Session(engine) as s:
        return is_own_write(s, st)
POLL_KEY = "plan_source_last_poll"


def check_plan_source(engine: Engine, settings: Settings, clock: Clock, *, now_real: float | None = None,
                      fetcher: PlanFetcher | None = None) -> str | None:
    """v0.26: the agent's plan_reload step for a SharePoint source. At most one metadata call per
    plan.poll_seconds (real time, app_state POLL_KEY); then exactly check_plan_file() with the SharePoint fetcher
    (an unchanged cTag is never downloaded). Returns like check_plan_file, None when not due."""
    now = now_real if now_real is not None else time.time()
    with Session(engine) as s:
        last = get_state(s, POLL_KEY)
        interval = poll_seconds(s, settings)
        fetcher = fetcher or make_plan_fetcher(settings, s)
    try:
        if last is not None and now - float(last) < interval:
            return None
    except ValueError:
        pass
    with Session(engine) as s, s.begin():
        set_state(s, POLL_KEY, repr(now))
    return check_plan_file(engine, settings, clock, fetcher=fetcher, now_real=now)


def _epoch(naive_utc) -> float:  # noqa: ANN001 - datetime
    return naive_utc.replace(tzinfo=UTC).timestamp()


def _record(engine: Engine, fetcher: PlanFetcher, st: PlanStat | None, *, ok: bool, error: str | None) -> None:
    """Last-read bookkeeping must never stop the plan step (the database may be busy)."""
    try:
        with Session(engine) as s, s.begin():
            record_read(s, source_type=fetcher.source_type, stat=st, label=fetcher.label, ok=ok, error=error)
    except Exception:  # noqa: BLE001
        log.warning("plan last-read not recorded", extra={"fields": {"event": "plan_last_read_failed"}})


def _refresh_unchanged(engine: Engine, fetcher: PlanFetcher, st: PlanStat, *, ok: bool) -> None:
    """Same content as last time: only repair a stale "last read" (file back after missing, or another
    Admin-chosen file with identical bytes). Never an import, never an event."""
    try:
        with Session(engine) as s:
            lr = last_read(s)
        if lr is not None and lr.get("error") != NOT_FOUND and lr.get("label") == fetcher.label \
                and lr.get("type") == fetcher.source_type and lr.get("etag") == st.etag:
            return  # (v0.26: also refreshed when the source type or the eTag changed; local: both unchanged)
        with Session(engine) as s, s.begin():
            tasks = s.scalar(select(func.count()).select_from(Task).where(Task.removed.is_(False)))
            record_read(s, source_type=fetcher.source_type, stat=st, label=fetcher.label, ok=ok,
                        error=None if ok else (lr or {}).get("error"), tasks=tasks if ok else None)
    except Exception:  # noqa: BLE001
        log.warning("plan last-read not recorded", extra={"fields": {"event": "plan_last_read_failed"}})


def run_import_safe(engine: Engine, path: Path, settings: Settings, clock: Clock):  # noqa: ANN201
    from cutover.engine.plan_store import run_import  # local: plan_store imports many engine modules

    return run_import(engine, make_plan_source(settings, path), settings, clock, actor=ACTOR)
