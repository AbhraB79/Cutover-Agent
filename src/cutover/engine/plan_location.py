"""Which plan file is in force (v0.24, Client Configurability 1b).

Precedence: a VALID Admin value (client_settings plan.location, a file NAME inside the plan folder) >
PLAN_PATH from .env. The plan folder is the folder of PLAN_PATH: the Admin can only pick another .xlsx
file next to it, never a path. With nothing set in the Admin tab, everything is exactly as before v0.24:
with_plan_path() returns the SAME Settings object.

How it reaches every reader: engine.runtime_config.resolve_settings() (agent tick, UI pages, CLIs) puts
the effective path into settings.plan_path, so the Plan page, the Test lab (upload, reset, shift), the
write-back and the plan watcher all use the file in force without their own lookup.
make_plan_fetcher() is THE factory for the read-only fetch layer (adapters/plan_fetch.py).

Cutover Manager writes (v0.27; before: Admin) call require_cutover_manager() first (tests/test_admin_access.py
CM_WRITERS) and need the typed confirmation CONFIRM_WORD while tasks exist: switching plan files marks
every task that is not in the new file removed on the next import. probe_location() ("Test source" on the
Production Cutover page) is read-only.

v0.26 (1c): plan.source_type "sharepoint" (plan.sharepoint_url, plan.poll_seconds). The plan is then read by the
agent through SharePointFetcher; settings.plan_path becomes SHAREPOINT_NAME, a local name that never exists, so
no local reader or writer (Plan page, Test lab, write-back) can touch a stale local file by accident (explicit
refusals sit on top: refuse_if_sharepoint()). The first read of a newly configured location is a normal import.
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

from cutover.adapters.plan_fetch import (
    FETCHERS,
    SOURCE_LOCAL,
    SOURCE_SHAREPOINT,
    PlanFetcher,
    PlanLocationError,
    PlanSourceError,
    PlanStat,
    SharePointFetcher,
)
from cutover.config import Settings
from cutover.db import ClientSetting, Task, get_state, set_state, utcnow_naive
from cutover.engine.cm_access import CutoverManagerActor, require_cutover_manager
from cutover.engine.client_settings import (
    PLAN_LOCATION,
    PLAN_POLL_SECONDS,
    PLAN_SHAREPOINT_URL,
    PLAN_SOURCE_TYPE,
    POLL_DEFAULT,
    SettingError,
    clear_plan_value,
    get_value,
    set_plan_value,
    validate_plan_location,
    validate_plan_source_type,
    validate_sharepoint_url,
)
from cutover.redact import safe_error

log = logging.getLogger(__name__)

ORIGIN_ADMIN = "admin"
ORIGIN_ENV = "env"
ORIGIN_LABELS = {ORIGIN_ADMIN: "Production Cutover page", ORIGIN_ENV: ".env PLAN_PATH"}
SOURCE_LABELS = {SOURCE_LOCAL: "Local file", SOURCE_SHAREPOINT: "SharePoint"}
CONFIRM_WORD = "CHANGE PLAN"
# Used when the location cannot be resolved (database unreadable): a name the validator never accepts and
# that never exists, so nothing is imported or written back this tick instead of a possibly wrong file.
UNRESOLVED_NAME = ".~plan-unresolved.xlsx"
# v0.26: settings.plan_path while the plan comes from SharePoint: never accepted by the validator, never exists.
SHAREPOINT_NAME = ".~plan-sharepoint.xlsx"
SHAREPOINT_REFUSAL = ("The plan comes from SharePoint (a controlled plan): this action never modifies it. "
                      "Switch the plan source to Local file on the Production Cutover page to use it.")
LAST_READ_KEY = "plan_source_last_read"


@dataclass(frozen=True)
class EffectivePlan:
    source_type: str
    path: Path
    origin: str  # ORIGIN_ADMIN | ORIGIN_ENV
    folder: Path
    url: str | None = None  # SharePoint only

    @property
    def name(self) -> str:
        if self.source_type == SOURCE_SHAREPOINT:
            return sharepoint_label(self.url)
        return self.path.name


def sharepoint_label(url: str | None) -> str:
    from urllib.parse import unquote, urlsplit

    if not url:
        return "(SharePoint location not set)"
    return unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])


def is_sharepoint(settings: Settings) -> bool:
    """True when resolved settings carry the SharePoint placeholder path (no database read needed)."""
    return Path(settings.plan_path).name == SHAREPOINT_NAME


def refuse_if_sharepoint(settings: Settings) -> str | None:
    """The one message every local plan writer / importer returns under a SharePoint source."""
    return SHAREPOINT_REFUSAL if is_sharepoint(settings) else None


def plan_folder(settings: Settings) -> Path:
    """The folder of PLAN_PATH (unchanged by with_plan_path: the Admin file lives in the same folder)."""
    return Path(settings.plan_path).parent


def effective_plan(s: Session, settings: Settings) -> EffectivePlan:
    source_type = get_value(s, settings, PLAN_SOURCE_TYPE) or SOURCE_LOCAL
    folder = plan_folder(settings)
    if source_type == SOURCE_SHAREPOINT:
        return EffectivePlan(source_type, folder / SHAREPOINT_NAME, ORIGIN_ADMIN, folder,
                             get_value(s, settings, PLAN_SHAREPOINT_URL))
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
    """THE factory: the fetcher for the plan in force (local file or, v0.26, SharePoint through Graph)."""
    eff = effective_plan(session, settings)
    if eff.source_type == SOURCE_SHAREPOINT:
        return _sharepoint_fetcher(session.get_bind(), settings, eff.url)
    cls = FETCHERS[eff.source_type]
    folder = eff.folder if eff.origin == ORIGIN_ADMIN else None
    return cls(eff.path, folder)  # type: ignore[call-arg] - every 1b fetcher is a LocalFileSource


def _sharepoint_fetcher(engine, settings: Settings, url: str | None) -> PlanFetcher:  # noqa: ANN001
    from cutover.adapters.graph_client import GraphError
    from cutover.engine.ms_connection import make_graph_client

    if not url:
        return Unavailable(sharepoint_label(url), "SharePoint location not set", "config")
    try:
        client = make_graph_client(engine, settings, file_url=url)
    except GraphError as exc:
        return Unavailable(sharepoint_label(url), str(exc), exc.kind)
    return FETCHERS[SOURCE_SHAREPOINT](client, url)  # type: ignore[call-arg]


class Unavailable(PlanFetcher):
    """A SharePoint source that cannot even be built (settings or secret missing, mock refused): every read
    reports the reason in safe words, nothing is imported."""

    source_type = SOURCE_SHAREPOINT
    version_reliable = True

    def __init__(self, label: str, reason: str, kind: str) -> None:
        self._label, self.reason, self.kind = label, reason, kind

    @property
    def label(self) -> str:
        return self._label

    def stat(self) -> PlanStat | None:
        raise PlanSourceError(self.reason, self.kind)

    def fetch(self):  # noqa: ANN201
        raise PlanSourceError(self.reason, self.kind)


def plan_writer(settings: Settings):  # noqa: ANN201 - ExcelPlanSource | None
    """The plan source handed to every per-event writer (reply handlers, overrides, simulated Inbox / Teams):
    the local Excel plan exactly as before, or None under SharePoint (then only the agent's batched
    plan_writeback step writes, and only when the Admin turned write-back on)."""
    if is_sharepoint(settings):
        return None
    from cutover.adapters.plan_excel import make_plan_source

    return make_plan_source(settings)


def poll_seconds(s: Session, settings: Settings) -> int:
    return int(get_value(s, settings, PLAN_POLL_SECONDS) or POLL_DEFAULT)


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


def probe_location(s: Session, cm: CutoverManagerActor, settings: Settings, name: str) -> SourceTest:
    """Read the candidate file and run every import rule WITHOUT writing anything (no row, no event).
    would_add / would_remove compare its Task IDs with the active tasks in the database."""
    require_cutover_manager(cm, settings)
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


def probe_sharepoint(s: Session, cm: CutoverManagerActor, settings: Settings, url: str) -> SourceTest:
    """Test source for a SharePoint URL: one metadata call and one download through Graph, every import rule on
    a private temp copy, the added / removed counts against the database. Writes NOTHING (no row, no event)."""
    require_cutover_manager(cm, settings)
    from cutover.adapters.plan_excel import make_plan_source
    from cutover.engine.plan_store import preview_plan

    try:
        clean = validate_sharepoint_url(url)
    except SettingError as exc:
        return SourceTest(False, "(invalid URL)", error=str(exc))
    fetcher = _sharepoint_fetcher(s.get_bind(), settings, clean)
    name = fetcher.label
    try:
        fetched = fetcher.fetch()
        with fetched.local_path() as local:
            result = preview_plan(make_plan_source(settings, local), settings)
    except PlanSourceError as exc:
        return _logged(SourceTest(False, name, error=str(exc)))
    except Exception as exc:  # noqa: BLE001 - corrupt, too large: report, change nothing
        return _logged(SourceTest(False, name, error=safe_error(exc)))
    report = result.report
    ids = {t.task_id for t in result.tasks}
    active = _active_tasks(s)
    return _logged(SourceTest(
        ok=report.ok, name=name, error=report.fatal, size=fetched.stat.size, version=fetched.stat.version,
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


def set_location(s: Session, cm: CutoverManagerActor, settings: Settings, name: str, *,
                 confirm: str | None = None) -> str:
    """Store plan.location (caller commits): valid name, an existing file inside the plan folder, and the
    typed confirmation while tasks exist. One client_setting_changed audit event (file names only)."""
    require_cutover_manager(cm, settings)
    path = _target_path(settings, name)
    if not path.is_file():
        raise SettingError("file not found in the plan folder")
    _confirm(s, settings, path, confirm)
    return set_plan_value(s, cm, settings, PLAN_LOCATION, path.name)


def clear_location(s: Session, cm: CutoverManagerActor, settings: Settings, *, confirm: str | None = None) -> str | None:
    """Back to PLAN_PATH from .env (caller commits). While tasks exist this needs the typed confirmation:
    the .env file may be a different plan (settings here may already carry the Admin file, so the .env
    path is not known for certain; asking is the safe side)."""
    require_cutover_manager(cm, settings)
    if s.get(ClientSetting, PLAN_LOCATION) is None:
        return None
    if _active_tasks(s) and (confirm or "").strip() != CONFIRM_WORD:
        raise SettingError(f"tasks exist: type {CONFIRM_WORD} to change the plan file")
    return clear_plan_value(s, cm, settings, PLAN_LOCATION)


def set_source(s: Session, cm: CutoverManagerActor, settings: Settings, source_type: str, *, url: str | None = None,
               confirm: str | None = None) -> str:
    """Choose the plan source (caller commits): "local" (the plan folder) or "sharepoint" with its file URL.
    While tasks exist, changing the source (type or URL) needs the typed CHANGE PLAN. Audited (key names and
    values: the URL is a location, never a secret)."""
    require_cutover_manager(cm, settings)
    kind = validate_plan_source_type(source_type)
    clean = validate_sharepoint_url(url or "") if kind == SOURCE_SHAREPOINT else None
    eff = effective_plan(s, settings)
    changes = kind != eff.source_type or (kind == SOURCE_SHAREPOINT and clean != eff.url)
    if changes and _active_tasks(s) and (confirm or "").strip() != CONFIRM_WORD:
        raise SettingError(f"tasks exist: type {CONFIRM_WORD} to change the plan source")
    if clean is not None:
        set_plan_value(s, cm, settings, PLAN_SHAREPOINT_URL, clean)
    return set_plan_value(s, cm, settings, PLAN_SOURCE_TYPE, kind)


def set_poll_seconds(s: Session, cm: CutoverManagerActor, settings: Settings, value: str) -> str:
    require_cutover_manager(cm, settings)
    return set_plan_value(s, cm, settings, PLAN_POLL_SECONDS, str(value))


# --- last read (written by the agent's plan watcher, shown on the Admin and Status pages) ----------------


def record_read(s: Session, *, source_type: str, stat: PlanStat | None, label: str, ok: bool,
                error: str | None = None, tasks: int | None = None) -> None:
    """Store the last read result (caller commits); only when something other than the time changed."""
    value = {"type": source_type, "label": label, "ok": ok, "error": error,
             "version": stat.version if stat else None, "size": stat.size if stat else None, "tasks": tasks}
    if stat is not None and stat.etag is not None:  # v0.26 remote sources only (local value unchanged)
        value["etag"] = stat.etag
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
    etag: str | None = None  # v0.26 SharePoint
    mock: bool = False  # v0.26: MS_GRAPH_MODE=mock -> every screen says MOCK
    url: str | None = None

    @property
    def source_label(self) -> str:
        label = SOURCE_LABELS.get(self.source_type, self.source_type)
        return f"{label} (MOCK)" if self.mock and self.source_type == SOURCE_SHAREPOINT else label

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
                        lr.get("version"), lr.get("size"), lr.get("tasks"), lr.get("etag"),
                        settings.ms_graph_mode == "mock", eff.url)


def status_line(st: SourceStatus, fmt_time) -> str:  # noqa: ANN001 - ui.common.local
    """'Plan source: Local file · cutover_plan.xlsx (.env PLAN_PATH) · last read 10:42 · ok · 65 tasks'."""
    if st.source_type == SOURCE_SHAREPOINT:
        parts = [f"Plan source: {st.source_label}", st.name]
    else:
        parts = [f"Plan source: {SOURCE_LABELS.get(st.source_type, st.source_type)}",
                 f"{st.name} ({ORIGIN_LABELS.get(st.origin, st.origin)})"]
    if st.last_at is None:
        parts.append("not read by the agent yet")
    else:
        parts.append(f"last read {fmt_time(st.last_at)}")
        if st.etag:
            parts.append(f"eTag {st.etag}")
        parts.append("ok" if st.ok else f"error: {st.error or 'unknown'}")
        if st.ok and st.tasks is not None:
            parts.append(f"{st.tasks} tasks")
    return " · ".join(parts)
