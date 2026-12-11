"""Which plan file is in force (v0.24, Client Configurability 1b).

Precedence: a VALID Admin value (client_settings plan.location, a file NAME inside the plan folder) >
PLAN_PATH from .env. The plan folder is the folder of PLAN_PATH: the Admin can only pick another .xlsx
file next to it, never a path. With nothing set in the Admin tab, everything is exactly as before v0.24:
with_plan_path() returns the SAME Settings object.

How it reaches every reader: engine.runtime_config.resolve_settings() (agent tick, UI pages, CLIs) puts
the effective path into settings.plan_path, so the Plan page, the Test lab (upload, reset, shift), the
write-back and the plan watcher all use the file in force without their own lookup.
make_plan_fetcher() is THE factory for the read-only fetch layer (adapters/plan_fetch.py).

Admin writes (set_location / clear_location) call require_admin() first (tests/test_admin_access.py
ADMIN_WRITERS) and need the typed confirmation CONFIRM_WORD while tasks exist: switching plan files marks
every task that is not in the new file removed on the next import. probe_location() (the Admin's
"Test source") is read-only.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_fetch import FETCHERS, SOURCE_LOCAL, PlanFetcher, PlanLocationError, PlanStat
from cutover.config import Settings
from cutover.db import ClientSetting, Task, get_state, set_state, utcnow_naive
from cutover.engine.admin_access import AdminActor, require_admin
from cutover.engine.client_settings import (
    PLAN_LOCATION,
    PLAN_SOURCE_TYPE,
    SettingError,
    clear_value,
    get_value,
    set_value,
    validate_plan_location,
)
from cutover.redact import safe_error

log = logging.getLogger(__name__)

ORIGIN_ADMIN = "admin"
ORIGIN_ENV = "env"
ORIGIN_LABELS = {ORIGIN_ADMIN: "Admin", ORIGIN_ENV: ".env PLAN_PATH"}
SOURCE_LABELS = {SOURCE_LOCAL: "Local file"}
CONFIRM_WORD = "CHANGE PLAN"
# Used when the location cannot be resolved (database unreadable): a name the validator never accepts and
# that never exists, so nothing is imported or written back this tick instead of a possibly wrong file.
UNRESOLVED_NAME = ".~plan-unresolved.xlsx"
LAST_READ_KEY = "plan_source_last_read"


@dataclass(frozen=True)
class EffectivePlan:
    source_type: str
    path: Path
    origin: str  # ORIGIN_ADMIN | ORIGIN_ENV
    folder: Path

    @property
    def name(self) -> str:
        return self.path.name


def plan_folder(settings: Settings) -> Path:
    """The folder of PLAN_PATH (unchanged by with_plan_path: the Admin file lives in the same folder)."""
    return Path(settings.plan_path).parent


def effective_plan(s: Session, settings: Settings) -> EffectivePlan:
    source_type = get_value(s, settings, PLAN_SOURCE_TYPE) or SOURCE_LOCAL
    folder = plan_folder(settings)
    name = get_value(s, settings, PLAN_LOCATION)
    if name:
        return EffectivePlan(source_type, folder / name, ORIGIN_ADMIN, folder)
    return EffectivePlan(source_type, Path(settings.plan_path), ORIGIN_ENV, folder)


def with_plan_path(s: Session, settings: Settings) -> Settings:
    """settings with plan_path = the file in force; the SAME object when the Admin set nothing."""
    eff = effective_plan(s, settings)
    if eff.origin == ORIGIN_ENV or str(eff.path) == settings.plan_path:
        return settings
    return settings.model_copy(update={"plan_path": str(eff.path)})


def unresolved_path(settings: Settings) -> str:
    return str(plan_folder(settings) / UNRESOLVED_NAME)


def make_plan_fetcher(settings: Settings, session: Session) -> PlanFetcher:
    """THE factory: the fetcher for the plan in force. 1c adds a SharePoint class to FETCHERS."""
    eff = effective_plan(session, settings)
    cls = FETCHERS[eff.source_type]
    folder = eff.folder if eff.origin == ORIGIN_ADMIN else None
    return cls(eff.path, folder)  # type: ignore[call-arg] - every 1b fetcher is a LocalFileSource


# --- Admin: choose, test, record ---------------------------------------------------------------------


def candidate_files(settings: Settings) -> list[str]:
    """The .xlsx files the Admin may pick: valid names, real files inside the plan folder (sorted)."""
    folder = plan_folder(settings)
    try:
        entries = sorted(p for p in folder.iterdir())
    except OSError:
        return []
    out = []
    for p in entries:
        try:
            validate_plan_location(p.name)
            if p.is_file() and p.resolve().parent == folder.resolve():
                out.append(p.name)
        except (SettingError, OSError):
            continue
    return out


def _active_tasks(s: Session) -> set[str]:
    return set(s.scalars(select(Task.task_id).where(Task.removed.is_(False))))


def has_active_tasks(s: Session) -> bool:
    """True when changing the plan file needs the typed confirmation (UI hint; the writers check again)."""
    return bool(_active_tasks(s))


def _target_path(settings: Settings, name: str) -> Path:
    clean = validate_plan_location(name)
    path = plan_folder(settings) / clean
    try:
        inside = path.resolve().parent == plan_folder(settings).resolve()
    except OSError:
        inside = False
    if not inside:
        raise SettingError("the selected plan file is not inside the plan folder")
    return path


@dataclass(frozen=True)
class SourceTest:
    """Result of "Test source": counts and our own header names only, never cell text."""

    ok: bool
    name: str
    error: str | None = None
    size: int | None = None
    version: str | None = None
    tasks: int = 0
    would_add: int = 0
    would_remove: int = 0
    missing_headers: tuple[str, ...] = ()


def probe_location(s: Session, admin: AdminActor, settings: Settings, name: str) -> SourceTest:
    """Read the candidate file and run every import rule WITHOUT writing anything (no row, no event).
    would_add / would_remove compare its Task IDs with the active tasks in the database."""
    require_admin(admin, settings)
    from cutover.adapters.plan_excel import make_plan_source
    from cutover.adapters.plan_fetch import LocalFileSource
    from cutover.engine.plan_store import preview_plan

    try:
        path = _target_path(settings, name)
    except SettingError as exc:
        return SourceTest(False, str(name)[:100], error=str(exc))
    fetcher = LocalFileSource(path, plan_folder(settings))
    try:
        st = fetcher.stat()
        if st is None:
            return _logged(SourceTest(False, path.name, error="file not found"))
        result = preview_plan(make_plan_source(settings, path), settings)
    except PlanLocationError as exc:
        return _logged(SourceTest(False, path.name, error=str(exc)))
    except Exception as exc:  # noqa: BLE001 - unreadable, locked, too large: report, change nothing
        return _logged(SourceTest(False, path.name, error=safe_error(exc)))
    report = result.report
    ids = {t.task_id for t in result.tasks}
    active = _active_tasks(s)
    return _logged(SourceTest(
        ok=report.ok, name=path.name, error=report.fatal, size=st.size, version=st.version,
        tasks=len(result.tasks), would_add=len(ids - active) if report.ok else 0,
        would_remove=len(active - ids) if report.ok else 0,
        missing_headers=tuple(_missing_headers(report.fatal))))


def _missing_headers(fatal: str | None) -> list[str]:
    from cutover.adapters.plan_base import COLUMN_MAP

    prefix = "Required column(s) missing: "
    if not fatal or not fatal.startswith(prefix):
        return []
    return [h for h in fatal[len(prefix):].split(", ") if h in COLUMN_MAP]  # only our own header names


def _logged(t: SourceTest) -> SourceTest:
    log.info("plan source tested", extra={"fields": {"event": "plan_source_tested", "ok": t.ok,
                                                     "tasks": t.tasks, "would_add": t.would_add,
                                                     "would_remove": t.would_remove}})
    return t


def needs_confirmation(s: Session, settings: Settings, new_path: Path) -> bool:
    """True when the file in force would change while tasks exist."""
    current = effective_plan(s, settings).path
    return new_path != current and bool(_active_tasks(s))


def _confirm(s: Session, settings: Settings, new_path: Path, confirm: str | None) -> None:
    if needs_confirmation(s, settings, new_path) and (confirm or "").strip() != CONFIRM_WORD:
        raise SettingError(f"tasks exist: type {CONFIRM_WORD} to change the plan file")


def set_location(s: Session, admin: AdminActor, settings: Settings, name: str, *,
                 confirm: str | None = None) -> str:
    """Store plan.location (caller commits): valid name, an existing file inside the plan folder, and the
    typed confirmation while tasks exist. One client_setting_changed audit event (file names only)."""
    require_admin(admin, settings)
    path = _target_path(settings, name)
    if not path.is_file():
        raise SettingError("file not found in the plan folder")
    _confirm(s, settings, path, confirm)
    return set_value(s, admin, settings, PLAN_LOCATION, path.name)


def clear_location(s: Session, admin: AdminActor, settings: Settings, *, confirm: str | None = None) -> str | None:
    """Back to PLAN_PATH from .env (caller commits). While tasks exist this needs the typed confirmation:
    the .env file may be a different plan (settings here may already carry the Admin file, so the .env
    path is not known for certain; asking is the safe side)."""
    require_admin(admin, settings)
    if s.get(ClientSetting, PLAN_LOCATION) is None:
        return None
    if _active_tasks(s) and (confirm or "").strip() != CONFIRM_WORD:
        raise SettingError(f"tasks exist: type {CONFIRM_WORD} to change the plan file")
    return clear_value(s, admin, settings, PLAN_LOCATION)


# --- last read (written by the agent's plan watcher, shown on the Admin and Status pages) ----------------


def record_read(s: Session, *, source_type: str, stat: PlanStat | None, label: str, ok: bool,
                error: str | None = None, tasks: int | None = None) -> None:
    """Store the last read result (caller commits); only when something other than the time changed."""
    value = {"type": source_type, "label": label, "ok": ok, "error": error,
             "version": stat.version if stat else None, "size": stat.size if stat else None, "tasks": tasks}
    old = last_read(s)
    if old is not None and {k: old.get(k) for k in value} == value:
        return
    set_state(s, LAST_READ_KEY, json.dumps({**value, "at": utcnow_naive().isoformat()}))


def last_read(s: Session) -> dict | None:
    raw = get_state(s, LAST_READ_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class SourceStatus:
    """One view model for the Admin section and the Status line."""

    source_type: str
    name: str
    origin: str
    last_at: datetime | None
    ok: bool | None
    error: str | None
    version: str | None
    size: int | None
    tasks: int | None

    def as_dict(self) -> dict:
        return asdict(self)


def source_status(s: Session, settings: Settings) -> SourceStatus:
    eff = effective_plan(s, settings)
    lr = last_read(s) or {}
    at = None
    try:
        at = datetime.fromisoformat(lr["at"]) if lr.get("at") else None
    except (TypeError, ValueError):
        at = None
    return SourceStatus(eff.source_type, eff.name, eff.origin, at, lr.get("ok"), lr.get("error"),
                        lr.get("version"), lr.get("size"), lr.get("tasks"))


def status_line(st: SourceStatus, fmt_time) -> str:  # noqa: ANN001 - ui.common.local
    """'Plan source: Local file · cutover_plan.xlsx (.env PLAN_PATH) · last read 10:42 · ok · 65 tasks'."""
    parts = [f"Plan source: {SOURCE_LABELS.get(st.source_type, st.source_type)}",
             f"{st.name} ({ORIGIN_LABELS.get(st.origin, st.origin)})"]
    if st.last_at is None:
        parts.append("not read by the agent yet")
    else:
        parts.append(f"last read {fmt_time(st.last_at)}")
        parts.append("ok" if st.ok else f"error: {st.error or 'unknown'}")
        if st.ok and st.tasks is not None:
            parts.append(f"{st.tasks} tasks")
    return " · ".join(parts)
