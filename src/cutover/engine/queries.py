"""Read-only questions about the cutover, shared by the dashboard (FR-13) and the
chatbot tools (FR-10, FR-12). Code computes every number; the LLM only phrases.

WHY one snapshot for both: the dashboard and the chatbot must never disagree.
Both call snapshot(), which reuses the same readiness (FR-02), status, follow-up
(FR-05) and schedule forecast (FR-11) logic as the agent, then keeps only the rows
the Principal may see (engine.access). Nothing here writes; callers pass a
read-only session.

The FR-11 forecast is computed over ALL tasks (a hidden predecessor still delays a
visible task), then redacted: cutover-level numbers are shown to every role, but a
critical-path task outside the viewer's scope appears only as "hidden task".
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import Event, Message, Task, is_paused
from cutover.engine import followups
from cutover.engine.cutover_start import SOURCE_NONE, effective_cutover_start
from cutover.engine.access import AccessError, Principal, visible_task_ids
from cutover.engine.forecast import ASSUMPTIONS, CutoverForecast
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import Category, classify
from cutover.engine.readiness import is_overdue
from cutover.engine.status import COMPLETED, NOT_STARTED, canonical
from cutover.engine.task_repo import compute_forecast, load_task_views
from cutover.redact import redact

# Phase 14: the readiness categories (engine.categories) ARE the groups everywhere. GROUPS is the
# stacked-bar order (dark/light alternation validated in tests/test_theme.py); tiles and tabs use
# categories.ORDER. GROUP_LABEL is the one wording used by every page, chart and chat tool.
GROUPS: tuple[str, ...] = (Category.COMPLETED, Category.READY_NOTIFIED, Category.UNASSIGNED, Category.WAITING,
                           Category.HELD, Category.BLOCKED)
GROUP_LABEL: dict[str, str] = dict(CATEGORY_LABEL)
_STAGE_BY_STEP = {followups.BACKUP: "backup", followups.WORKSTREAM_LEAD: "workstream lead",
                  followups.MANAGER: "manager", followups.LEADERSHIP: "leadership"}


@dataclass(frozen=True)
class Blocker:
    task_id: str | None  # None = predecessor outside the viewer's scope (hidden)
    name: str | None
    status: str | None


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    name: str
    phase: str | None
    stream: str | None
    system: str | None
    status: str
    group: str
    primary_email: str | None
    backup_email: str | None
    planned_start: datetime | None
    planned_end: datetime | None  # from the plan, or derived from CUTOVER_START (planned_end_derived)
    actual_end: datetime | None
    critical: bool  # Critical=Y in the plan, or on the forecast critical path (FR-11)
    overdue: bool
    minutes_late: int
    blockers: tuple[Blocker, ...]
    last_comment: str | None
    status_reason: str | None  # why it is Blocked / On Hold (latest status change reason)
    ladder_stage: str | None  # follow-up ladder (FR-05/FR-11); None = not applicable
    next_followup: str | None
    next_followup_at: datetime | None
    # FR-11 forecast (None when the task cannot be forecast; see cannot_forecast)
    planned_end_derived: bool = False
    forecast_end: datetime | None = None
    forecast_lower_bound: bool = False  # "at least": blocked / unknown start upstream
    slip_min: int | None = None
    on_critical_path: bool = False
    at_risk: bool = False
    cannot_forecast: str | None = None
    forecast_note: str = ""
    # Phase 12: Auto summary task (completed by code; excluded from every KPI count) and child progress
    auto_summary: bool = False
    children_done: int = 0
    children_total: int = 0
    team: str | None = None  # plan "Team" column (a workstream is the Stream column, not Team)
    owner: str | None = None  # Assigned To, else the primary email
    # Phase 14: why the task is in its category (waiting on X / quarantined / email due on the next tick)
    category_note: str = ""
    # Phase 18: plan columns "Reviewed" / "Category": INFORMATION ONLY (shown on the Dashboard; no rule reads them)
    reviewed: bool = False
    plan_category: str | None = None
    # fix-chat-schedule-questions: plan fields for the chat's get_task / find_tasks / schedule tools (read-only).
    # schedule_start = the plan's start, else the forecast baseline start derived from the cutover start (the
    # same CPM baseline that derives planned_end above), so chat start/end times are the app's one schedule.
    schedule_start: datetime | None = None
    schedule_start_derived: bool = False
    duration_min: int | None = None  # plan Duration in minutes (working time as imported)
    predecessor_ids: tuple[str, ...] = ()  # ALL predecessors (open or not, visible or not: callers mask hidden)
    assigned_to: str | None = None  # plan Assigned To (a name)
    backup_name: str | None = None  # plan Backup (a name)
    parent_id: str | None = None  # Phase 12 Parent Task ID
    completion_mode: str = "Manual"
    comments: str | None = None  # the plan's Comments cell + reply notes (untrusted free text)
    # feat-review-gate: held by the review gate (Not Started, Reviewed not Yes, gate on, plan has the column)
    awaiting_review: bool = False


@dataclass(frozen=True)
class PathStep:
    task_id: str | None  # None = outside the viewer's scope (hidden)
    name: str | None
    forecast_end: datetime | None
    slip_min: int | None


@dataclass(frozen=True)
class ForecastView:
    """FR-11 cutover-level forecast as one viewer may see it."""

    available: bool
    planned_end: datetime | None
    forecast_end: datetime | None
    slip_min: int | None
    lower_bound: bool
    threshold_min: int
    anchor: datetime | None  # effective cutover start (Test lab setting or CUTOVER_START)
    critical_path: tuple[PathStep, ...]
    cannot_forecast_total: int  # over the whole plan (a count leaks no task details)
    assumptions: tuple[str, ...] = ASSUMPTIONS
    contact_gaps: tuple[str, ...] = ()  # roles with nobody in People (Cutover Manager / Leadership view)
    anchor_source: str = SOURCE_NONE  # where anchor comes from (cutover_start.SOURCE_*): a fixed label

    @property
    def slipping(self) -> bool:
        return self.available and self.slip_min is not None and self.slip_min >= self.threshold_min


@dataclass
class Snapshot:
    now: datetime
    paused: bool
    principal: Principal
    rows: list[TaskRow] = field(default_factory=list)
    forecast: ForecastView | None = None

    def by_id(self) -> dict[str, TaskRow]:
        return {r.task_id: r for r in self.rows}


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


def _last_line(text: str | None) -> str | None:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else None


def _status_reasons(s: Session, ids: set[str]) -> dict[str, tuple[str, str]]:
    """task_id -> (status it changed to, reason) of the most recent status change."""
    out: dict[str, tuple[str, str]] = {}
    for ev in s.scalars(select(Event).where(Event.event_type.in_(("task_status_changed", "task_status_override")),
                                            Event.entity_id.in_(ids)).order_by(Event.id)):
        after = json.loads(ev.after_json or "{}")
        out[ev.entity_id] = (after.get("status", ""), ev.reason or "")
    return out


def _ladder(f: followups.FollowupFacts, settings: Settings, overdue: bool) -> tuple[str | None, str | None,
                                                                                  datetime | None]:
    done = sorted(f.done, key=lambda d: d.fired_at)
    nxt = followups.upcoming(f, settings)
    eligible = followups.ineligible_reason(f) is None
    if done:
        last = done[-1]
        if nxt is None and last.step == followups.LEADERSHIP:
            stage = "finished"
        elif last.step in _STAGE_BY_STEP:
            stage = _STAGE_BY_STEP[last.step]
        else:
            stage = f"reminder {last.number}" if last.number <= 2 else "reminder 3+"
    elif eligible and overdue:
        stage = "not started"
    else:
        return None, None, None
    if not eligible:
        return stage, None, None
    label = None
    if nxt:
        label = f"reminder {nxt.number}" if nxt.step == followups.REMINDER else _STAGE_BY_STEP[nxt.step]
    return stage, label, (nxt.due_at if nxt else None)


def _contact_gaps(s: Session, settings: Settings) -> tuple[str, ...]:
    """Escalation roles nobody fills (FR-11): shown so the gap is fixed before go-live."""
    leads, managers, leadership = followups.load_contacts(s)
    gaps = []
    streams = sorted({(t or "").strip() for t in s.scalars(select(Task.stream).where(Task.removed.is_(False)))} - {""})
    missing = [st for st in streams if st.casefold() not in leads]
    if missing:
        gaps.append(f"No Workstream Lead in People for stream(s): {', '.join(missing)}")
    if not settings.cutover_manager_email and not managers:
        gaps.append("No Cutover Manager: set CUTOVER_MANAGER_EMAIL or add a 'Cutover Manager' to People")
    if not leadership:
        gaps.append("No 'Leadership' person in People: the last escalation step reaches nobody")
    return tuple(gaps)


def _forecast_view(fc: CutoverForecast, visible: set[str], s: Session, principal: Principal,
                   settings: Settings) -> ForecastView:
    path = tuple(
        PathStep(tid, fc.tasks[tid].name, fc.tasks[tid].forecast_end, fc.tasks[tid].slip_min) if tid in visible
        else PathStep(None, None, None, None)  # hidden: only its position on the path
        for tid in fc.critical_path)
    anchor, source = effective_cutover_start(s, settings)
    return ForecastView(
        available=fc.available, planned_end=fc.planned_end, forecast_end=fc.forecast_end, slip_min=fc.slip_min,
        lower_bound=fc.lower_bound, threshold_min=settings.forecast_slip_threshold_min,
        anchor=anchor, anchor_source=source, critical_path=path, cannot_forecast_total=len(fc.cannot_forecast),
        contact_gaps=_contact_gaps(s, settings) if principal.sees_everything else ())


def snapshot(s: Session, principal: Principal, now: datetime, settings: Settings) -> Snapshot:
    """Everything the viewer may see, computed with the agent's own rules."""
    tz = now.tzinfo or UTC
    paused = is_paused(s)
    visible = visible_task_ids(s, principal)
    views = load_task_views(s, tz, settings)  # all tasks: readiness needs predecessors outside the scope too
    facts = followups.load_facts(s, tz, settings=settings)
    reasons = _status_reasons(s, visible)
    tasks = {t.task_id: t for t in s.scalars(select(Task).where(Task.task_id.in_(visible)))}
    fc = compute_forecast(s, now, settings)
    kids: dict[str, list[str]] = {}
    for tid, parent in s.execute(select(Task.task_id, Task.parent_id).where(Task.removed.is_(False),
                                                                           Task.parent_id.is_not(None))):
        kids.setdefault(parent, []).append(tid)

    snap = Snapshot(now=now, paused=paused, principal=principal,
                    forecast=_forecast_view(fc, visible, s, principal, settings))
    for tid, v in views.items():  # plan order
        if tid not in visible:
            continue
        t = tasks[tid]
        cls = classify(v, views, now, paused)  # THE category (engine.categories), before any display tweak
        tf = fc.tasks.get(tid)
        derived = v.planned_end is None and tf is not None and tf.baseline_end is not None
        if derived:  # undated plan: overdue against the end derived from CUTOVER_START
            v = replace(v, planned_end=tf.baseline_end)
        overdue = is_overdue(v, now)
        late = int((now - v.planned_end).total_seconds() // 60) if overdue else 0
        blockers = tuple(
            Blocker(p, views[p].name, views[p].status) if p in visible and p in views
            else Blocker(None, None, None)  # hidden: not even its status (Phase 9, L1)
            for p in v.predecessors if p not in views or canonical(views[p].status) != COMPLETED)
        changed_to, why = reasons.get(tid, ("", ""))
        stage, nxt, nxt_at = _ladder(facts[tid], settings, overdue) if tid in facts else (None, None, None)
        snap.rows.append(TaskRow(
            task_id=tid, name=v.name, phase=t.phase, stream=t.stream, system=t.system, status=v.status,
            group=cls.category, primary_email=t.primary_email, backup_email=t.backup_email,
            planned_start=v.planned_start, planned_end=v.planned_end, actual_end=_aware(t.actual_end_utc, tz),
            critical=bool(t.critical) or bool(tf and tf.critical), overdue=overdue, minutes_late=late,
            blockers=blockers, last_comment=_last_line(t.comments),
            status_reason=why if why and canonical(changed_to) == canonical(v.status) else None,
            ladder_stage=stage, next_followup=nxt, next_followup_at=nxt_at,
            planned_end_derived=derived, forecast_end=tf.forecast_end if tf else None,
            forecast_lower_bound=bool(tf and tf.lower_bound), slip_min=tf.slip_min if tf else None,
            on_critical_path=bool(tf and tf.on_critical_path), at_risk=bool(tf and tf.at_risk),
            cannot_forecast=tf.cannot_forecast if tf else None, forecast_note=tf.note if tf else "",
            auto_summary=v.auto_summary,
            children_done=sum(canonical(views[c].status) == COMPLETED for c in kids.get(tid, []) if c in views),
            children_total=sum(c in views for c in kids.get(tid, [])),
            team=t.team, owner=(t.assigned_to or t.primary_email), category_note=cls.note,
            reviewed=t.review_status == "Yes", plan_category=t.category,
            schedule_start=v.planned_start or (tf.baseline_start if tf else None),
            schedule_start_derived=v.planned_start is None and tf is not None and tf.baseline_start is not None,
            duration_min=t.duration_min, predecessor_ids=tuple(v.predecessors), assigned_to=t.assigned_to,
            backup_name=t.backup, parent_id=t.parent_id, completion_mode=t.completion_mode or "Manual",
            comments=t.comments, awaiting_review=v.awaiting_review and canonical(v.status) == NOT_STARTED))
    return snap


# --- aggregations (pure: used by the dashboard and the progress_summary tool) ----------


def work_rows(rows: list[TaskRow]) -> list[TaskRow]:
    """Rows that are real work. Auto summary tasks are left out of every count (Phase 12):
    they only mirror their children, so counting them would count the same work twice."""
    return [r for r in rows if not r.auto_summary]


def kpis(rows: list[TaskRow]) -> dict[str, int | float]:
    """Counts per readiness category (engine.categories; each task in exactly one), plus the overdue overlay.
    The six category counts add up to 'total' (Auto summary tasks are left out, see work_rows)."""
    rows = work_rows(rows)
    groups = Counter(r.group for r in rows)
    total = len(rows)
    return {
        "total": total,
        **{str(c): groups[c] for c in CATEGORY_ORDER},
        "pct_complete": round(100 * groups[Category.COMPLETED] / total, 1) if total else 0.0,
        "overdue": sum(r.overdue for r in rows),
        "critical_overdue": sum(r.overdue and r.critical for r in rows),
    }


def progress_by(rows: list[TaskRow], dim: str) -> list[dict]:
    """One dict per phase/stream: counts per status group, total and % complete. Plan order."""
    if dim not in ("phase", "stream"):
        raise ValueError("dim must be 'phase' or 'stream'")
    rows = work_rows(rows)
    order: list[str] = []
    counts: dict[str, Counter] = {}
    for r in rows:
        key = (getattr(r, dim) or "(none)").strip() or "(none)"
        if key not in counts:
            order.append(key)
            counts[key] = Counter()
        counts[key][r.group] += 1
    out = []
    for key in order:
        c = counts[key]
        total = sum(c.values())
        out.append({dim: key, **{g: c[g] for g in GROUPS}, "total": total,
                    "pct_complete": round(100 * c["completed"] / total, 1) if total else 0.0})
    return out


def forecast_kpis(rows: list[TaskRow]) -> dict[str, int]:
    """Counts over the viewer's rows: at risk, on the critical path, cannot be forecast."""
    rows = work_rows(rows)
    return {"at_risk": sum(r.at_risk for r in rows), "on_critical_path": sum(r.on_critical_path for r in rows),
            "cannot_forecast": sum(r.cannot_forecast is not None for r in rows),
            "awaiting_review": awaiting_review(rows)}


def awaiting_review(rows: list[TaskRow]) -> int:
    """Tasks held by the review gate (feat-review-gate), Auto summary tasks left out: ONE count for the
    Readiness caption, the forecast card note and the chat."""
    return sum(r.awaiting_review for r in work_rows(rows))


def completion_curve(rows: list[TaskRow]) -> dict[str, list[tuple[datetime, int]]]:
    """Cumulative completed tasks over time: planned (by planned end) vs actual (by actual end)."""
    rows = work_rows(rows)
    planned = sorted(r.planned_end for r in rows if r.planned_end)
    actual = sorted(r.actual_end for r in rows if r.actual_end and r.group == "completed")
    return {"planned": [(t, i + 1) for i, t in enumerate(planned)],
            "actual": [(t, i + 1) for i, t in enumerate(actual)]}


# --- FR-14 Simulated Teams (read-only, role-scoped) -----------------------------------------


@dataclass(frozen=True)
class ChatView:
    chat_id: str
    task_id: str | None
    topic: str
    members: tuple[str, ...]
    created: datetime  # simulated, aware
    # (simulated time, body, sender) - body is untrusted text; sender None = posted by the agent
    messages: tuple[tuple[datetime, str, str | None], ...]


@dataclass(frozen=True)
class ChatPostView:
    """The agent's record of one FR-14 chat (incl. skipped / dry-run / failed ones)."""

    task_id: str
    episode: int
    state: str
    reason: str | None
    members: tuple[str, ...]
    excluded: dict
    when: datetime


def visible_chats(s: Session, principal: Principal, tz: tzinfo, cycle_id: int | None = None) -> list[ChatView]:
    """Mock Teams chats the viewer may see: everything for Cutover Manager / Leadership;
    otherwise chats about a task in the viewer's scope, or chats the viewer is a member of.
    Newest first. cycle_id: only that test cycle (Phase 11); None = all."""
    from cutover.db import MockChat, MockChatMessage

    visible = visible_task_ids(s, principal)
    me = (principal.email or "").lower()
    out = []
    q = select(MockChat).order_by(MockChat.sim_utc.desc(), MockChat.chat_id)
    if cycle_id is not None:
        q = q.where(MockChat.cycle_id == cycle_id)
    for c in s.scalars(q):
        members = tuple(json.loads(c.members_json or "[]"))
        if not (principal.sees_everything or c.task_id in visible or (me and me in members)):
            continue
        msgs = tuple((_aware(m.sim_utc, tz), m.body, m.sender_email) for m in s.scalars(
            select(MockChatMessage).where(MockChatMessage.chat_id == c.chat_id).order_by(MockChatMessage.sim_utc)))
        out.append(ChatView(c.chat_id, c.task_id, c.topic, members, _aware(c.sim_utc, tz), msgs))
    return out


def chat_posts(s: Session, principal: Principal, tz: tzinfo, cycle_id: int | None = None) -> list[ChatPostView]:
    """The agent's FR-14 decisions (sent / skipped / dry run / failed), for Cutover Manager and
    Leadership only: they show excluded members and reasons across all tasks. cycle_id: one test cycle."""
    from cutover.db import ChatPost

    if not principal.sees_everything:
        return []
    return [ChatPostView(p.task_id, p.episode, p.state, p.reason, tuple(json.loads(p.members_json or "[]")),
                         json.loads(p.excluded_json) if p.excluded_json else {}, _aware(p.sim_utc, tz))
            for p in s.scalars(select(ChatPost).where(*([ChatPost.cycle_id == cycle_id] if cycle_id is not None else []))
                               .order_by(ChatPost.sim_utc.desc(), ChatPost.id.desc()))]


# --- Readiness "All tasks" table (UI) ------------------------------------------------------


def last_notifications(s: Session, task_ids: set[str] | list[str]) -> dict[str, tuple[datetime, bool]]:
    """task_id -> (simulated UTC time, dry_run) of the newest outbound email about the task.

    Read from `messages` (mock deliveries, local copies of real sends and DRY_RUN copies), in
    simulated time so it lines up with planned times while time-travelling.
    """
    ids = list(task_ids)
    if not ids:
        return {}
    newest = (select(Message.task_id, func.max(Message.id).label("mid"))
              .where(Message.direction == "out", Message.task_id.in_(ids)).group_by(Message.task_id).subquery())
    rows = s.execute(select(Message.task_id, Message.sim_utc, Message.dry_run)
                     .join(newest, Message.id == newest.c.mid))
    return {tid: (sim.replace(tzinfo=UTC), bool(dry)) for tid, sim, dry in rows}


def summary_label(r: TaskRow) -> str:
    """'Summary (auto) · 12/19 done', plus the status once it is not simply Not Started."""
    label = f"Summary (auto) · {r.children_done}/{r.children_total} done"
    return label if canonical(r.status) == NOT_STARTED else f"{label} · {r.status}"


def task_table(rows: list[TaskRow], last: dict[str, tuple[datetime, bool]], tz: tzinfo, *,
               statuses: list[str] | None = None, streams: list[str] | None = None) -> list[dict]:
    """One display row per task (rows are already scoped to the viewer). Empty filter = all."""
    def fmt(dt: datetime | None) -> str:
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""

    out = []
    for r in rows:
        if statuses and r.status not in statuses:
            continue
        if streams and (r.stream or "") not in streams:
            continue
        sent = last.get(r.task_id)
        out.append({
            "Task ID": r.task_id, "Name": r.name, "Stream": r.stream or "", "Assignee": r.primary_email or "",
            "Status": summary_label(r) if r.auto_summary else r.status, "Planned start": fmt(r.planned_start),
            "Planned end": fmt(r.planned_end) + (" (derived)" if r.planned_end and r.planned_end_derived else ""),
            "Last notification": (fmt(sent[0]) + (" (dry run)" if sent[1] else "")) if sent else "-",
            "Next follow-up": f"{r.next_followup} at {fmt(r.next_followup_at)}" if r.next_followup_at else "-",
        })
    return out


# --- Audit log page (Cutover Manager and Leadership only) ----------------------------------

AUDIT_LIMITS = (50, 200, 500)
_DETAIL_MAX = 160
# The ONLY payload fields an audit row may show. Bodies, subjects, comments, prompts and
# addresses-as-data are never listed here (e.g. plan_update_failed carries comments).
_DETAIL_KEYS = ("decision", "intent", "kind", "state", "step", "number", "episode", "provider", "paused",
                "offset_seconds")


@dataclass(frozen=True)
class AuditRow:
    event_id: int
    sim_time: str
    real_time: str
    task_id: str | None
    event_type: str
    actor: str
    detail: str


def _payload(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _event_task_id(ev: Event, after: dict) -> str | None:
    if ev.entity_type in ("task", "notification") and ev.entity_id:
        return ev.entity_id
    tid = after.get("task_id")
    return str(tid) if tid else None


def _detail(ev: Event, before: dict, after: dict, secrets: tuple[str, ...] = ()) -> str:
    parts = []
    if "status" in after:
        parts.append(f"{before['status']} -> {after['status']}" if "status" in before else f"status {after['status']}")
    parts += [f"{k}={after[k]}" for k in _DETAIL_KEYS if after.get(k) not in (None, "", [], {})]
    if ev.reason:
        parts.append(" ".join(ev.reason.split()))
    text = redact("; ".join(str(p) for p in parts), secrets)
    return text if len(text) <= _DETAIL_MAX else text[:_DETAIL_MAX - 1] + "…"


def audit_log(s: Session, principal: Principal, tz: tzinfo, *, task_id: str | None = None,
              limit: int = 200, secrets: tuple[str, ...] = ()) -> list[AuditRow]:
    """Newest audit events first, as short redacted rows. Coordinators only (enforced here).
    secrets: configured secret values to blank out should one ever appear in a reason."""
    if not principal.sees_everything:
        raise AccessError("the audit log is for the Cutover Manager and Leadership only")
    q = select(Event).order_by(Event.id.desc()).limit(max(1, min(int(limit), max(AUDIT_LIMITS))))
    if task_id:
        q = q.where(or_(Event.entity_id == task_id,
                        Event.after_json.contains(json.dumps({"task_id": task_id})[1:-1])))

    def fmt(dt: datetime) -> str:
        return dt.replace(tzinfo=UTC).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")

    out = []
    for ev in s.scalars(q):
        before, after = _payload(ev.before_json), _payload(ev.after_json)
        tid = _event_task_id(ev, after)
        if task_id and tid != task_id:
            continue  # e.g. a message entity whose payload merely mentions the id
        out.append(AuditRow(event_id=ev.id, sim_time=fmt(ev.sim_utc), real_time=fmt(ev.real_utc), task_id=tid,
                            event_type=ev.event_type, actor=redact(ev.actor), detail=_detail(ev, before, after, secrets)))
    return out

