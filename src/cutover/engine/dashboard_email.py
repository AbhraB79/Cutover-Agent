"""FR-13 frequency-based push: the dashboard summary emailed every
DASHBOARD_EMAIL_INTERVAL_MIN to the Cutover Manager(s) and Leadership.

Schedule: simulated time is cut into clock-aligned slots of the interval
(slot = floor(minutes since epoch / interval)). The first tick inside a slot sends
that slot's digest; a later tick in the same slot sends nothing. A "+1 day" jump sends
ONE digest for the current slot, never a burst for the skipped ones.

Idempotency (golden rule 5): dashboard_digests.slot_key is unique and stores the
rendered text, so a restart, a second loop or the UI button can never send the same
slot twice, and Resend reproduces the same point-in-time report. Each recipient gets
one notifications row (kind dashboard_digest, sequence = digest id) and every email
goes through notifier.prepare_notification / deliver: pause, allow-list, DRY_RUN and
the real-send guard (clock offset, hourly cap) apply unchanged.

Content comes only from the shared read-only snapshot (engine.queries, full scope,
because only the Cutover Manager and Leadership receive it) filled into a fixed
template. No LLM.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import MailProvider, OutboundEmail, clean_header
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import DashboardDigest, Notification, current_cycle_id, is_paused, record_event, to_naive_utc, utcnow_naive
from cutover.engine.access import Principal, Role
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import progress_text
from cutover.engine.followups import load_contacts
from cutover.engine.notifier import NoteKey, NotifyReport, deliver, prepare_notification
from cutover.engine.queries import Snapshot, kpis, snapshot

log = logging.getLogger("cutover.dashboard_email")
AGENT = "agent"
KIND = "dashboard_digest"
TOP = 10
TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "dashboard_digest.txt"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


# --- pure part ---------------------------------------------------------------------------


def slot_start(now: datetime, interval_min: int) -> datetime:
    """Start (UTC) of the clock-aligned slot that contains `now`."""
    minutes = int((now.astimezone(UTC) - _EPOCH).total_seconds() // 60)
    return _EPOCH + timedelta(minutes=minutes - minutes % interval_min)


def slot_key(now: datetime, interval_min: int) -> str:
    return f"slot:{slot_start(now, interval_min):%Y-%m-%dT%H:%MZ}"


def recipients(settings: Settings, managers: tuple[str, ...], leadership: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for e in (settings.cutover_manager_email, *managers, *leadership):
        e = (e or "").strip().lower()
        if e and e not in out:
            out.append(e)
    return tuple(out)


def _when(dt: datetime | None, settings: Settings) -> str:
    return dt.astimezone(settings.tz).strftime("%Y-%m-%d %H:%M") if dt else "-"


def _dur(minutes: int | None) -> str:
    if minutes is None:
        return "-"
    sign = "+" if minutes > 0 else "-" if minutes < 0 else ""
    hours, mins = divmod(abs(minutes), 60)
    return f"{sign}{hours} h {mins} min" if hours else f"{sign}{mins} min"


def _clip(text: str | None, n: int = 60) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 3] + "..."


def render(snap: Snapshot, settings: Settings) -> tuple[str, str]:
    """(subject, body) of the digest. Pure: the snapshot already holds every number."""
    rows, fv = snap.rows, snap.forecast
    k = kpis(rows)
    if fv is not None and fv.available:
        at_least = "at least " if fv.lower_bound else ""
        state = ("OVER the threshold" if fv.slipping else "within the threshold")
        forecast = (f"  Planned end:     {_when(fv.planned_end, settings)}\n"
                    f"  Forecast end:    {at_least}{_when(fv.forecast_end, settings)}\n"
                    f"  Slip:            {_dur(fv.slip_min)} ({state} of {fv.threshold_min} min)\n"
                    f"  Critical path:   {' -> '.join(p.task_id or 'hidden task' for p in fv.critical_path) or '-'}")
        if fv.cannot_forecast_total:
            forecast += f"\n  Partial:         {fv.cannot_forecast_total} task(s) cannot be forecast"
    else:
        total = fv.cannot_forecast_total if fv else 0
        forecast = (f"  The cutover end cannot be forecast ({total} task(s) without enough schedule data; "
                    "set CUTOVER_START or plan dates).")
    overdue = sorted((r for r in rows if r.overdue), key=lambda r: -r.minutes_late)
    at_risk = sorted((r for r in rows if r.at_risk), key=lambda r: -(r.slip_min or 0))

    def lines(items, fmt) -> str:  # noqa: ANN001
        if not items:
            return "  (none)"
        out = [fmt(r) for r in items[:TOP]]
        if len(items) > TOP:
            out.append(f"  ... and {len(items) - TOP} more (see the dashboard)")
        return "\n".join(out)

    body = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        now=_when(snap.now, settings), timezone=settings.timezone,
        paused="PAUSED (no automatic emails or chats until the Cutover Manager resumes)" if snap.paused else "running",
        total=k["total"], progress=progress_text(k["pct_complete"]),
        categories="\n".join(f"  {CATEGORY_LABEL[c] + ':':<18}{k[str(c)]}" for c in CATEGORY_ORDER),
        overdue=k["overdue"], critical_overdue=k["critical_overdue"], forecast=forecast,
        overdue_lines=lines(overdue, lambda r: f"  - {r.task_id}  {_clip(r.name)}  {r.minutes_late} min late, "
                                               f"{r.status}{', CRITICAL' if r.critical else ''}"),
        at_risk_lines=lines(at_risk, lambda r: f"  - {r.task_id}  {_clip(r.name)}  slip {_dur(r.slip_min)}"
                                               f"{', on the critical path' if r.on_critical_path else ''}"),
        gaps="\n".join(f"  - {g}" for g in (fv.contact_gaps if fv else ())) or "  (none)",
        link=f"Dashboard: {settings.dashboard_url}" if settings.dashboard_url else "Dashboard: open the agent UI.",
        interval=settings.dashboard_email_interval_min)
    slip = f", forecast slip {_dur(fv.slip_min)}" if fv is not None and fv.available else ""
    subject = f"Cutover status {_when(snap.now, settings)}: {progress_text(k['pct_complete'])}, " \
              f"{k['overdue']} overdue{slip}"
    prefix = settings.email_subject_prefix.strip()
    return clean_header(f"{prefix} {subject}".strip()), body


# --- DB part ------------------------------------------------------------------------------


@dataclass
class DigestReport:
    paused: bool = False
    created: str | None = None  # slot key of a digest created now
    notify: NotifyReport = field(default_factory=NotifyReport)

    def anything_new(self) -> bool:
        return self.created is not None or self.notify.anything_new()


def _email(d: DashboardDigest, to: str) -> OutboundEmail:
    return OutboundEmail(to=to, subject=d.subject, body=d.body, task_id=None)


def render_for_notification(s: Session, n: Notification) -> OutboundEmail:
    """Resend: the stored point-in-time digest, to the same recipient."""
    d = s.get(DashboardDigest, n.sequence)
    if d is None:
        raise ValueError("the dashboard digest behind this notification is no longer available")
    return _email(d, n.recipient)


def send_digest(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock, *,
                manual: bool = False, actor: str = AGENT) -> DigestReport:
    """Send the digest of the current slot (or a manual one). Safe to call every loop."""
    report = DigestReport()
    now = clock.now()
    sim = to_naive_utc(now)
    key = f"manual:{now.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}" if manual else slot_key(
        now, settings.dashboard_email_interval_min)
    to_send: list[tuple[int, OutboundEmail]] = []
    try:
        with Session(engine) as s, s.begin():
            if is_paused(s):
                report.paused = report.notify.paused = True
                return report
            d = s.scalars(select(DashboardDigest).where(DashboardDigest.cycle_id == current_cycle_id(s),
                                                        DashboardDigest.slot_key == key)).one_or_none()
            if d is None:
                _, managers, leadership = load_contacts(s)
                to = recipients(settings, managers, leadership)
                subject, body = render(snapshot(s, Principal(Role.LEADERSHIP), now, settings), settings)
                d = DashboardDigest(slot_key=key, trigger="manual" if manual else "scheduled", subject=subject,
                                    body=body, recipients_json=json.dumps(to), sim_utc=sim, real_utc=utcnow_naive())
                s.add(d)
                s.flush()  # unique slot_key: IntegrityError if another process created it
                record_event(s, actor=actor, event_type="dashboard_digest_created", sim_utc=sim,
                             entity_type="digest", entity_id=key,
                             after={"digest_id": d.id, "recipients": list(to), "trigger": d.trigger},
                             reason="manual send" if manual else
                             f"every {settings.dashboard_email_interval_min} min (FR-13)")
                report.created = key
                if not to:
                    log.warning("dashboard digest without recipients", extra={"fields": {
                        "event": "dashboard_digest_no_recipients",
                        "hint": "set CUTOVER_MANAGER_EMAIL or add Cutover Manager / Leadership to People"}})
            for rcpt in json.loads(d.recipients_json):
                nkey = NoteKey(task_id=None, kind=KIND, recipient=rcpt, sequence=d.id)
                email = _email(d, rcpt)
                n_id = prepare_notification(s, mailer, settings, clock, nkey, lambda e=email: e, sim, report.notify)
                if n_id is not None:
                    to_send.append((n_id, email))
                if report.notify.auto_paused:
                    break
    except IntegrityError:
        log.info("digest raced", extra={"fields": {"event": "digest_race", "slot": key}})
        return report
    for n_id, email in to_send:
        deliver(engine, mailer, clock, n_id, email, actor=actor, report=report.notify, settings=settings)
    if report.created:
        log.info("dashboard digest", extra={"fields": {"event": "dashboard_digest", "slot": key,
                                                       "sent": len(report.notify.sent)}})
    return report


def last_and_next(engine: Engine, settings: Settings, now: datetime) -> tuple[DashboardDigest | None, datetime]:
    """Latest digest (any trigger) and the start of the next scheduled slot, in the current test cycle
    (for the Status page)."""
    with Session(engine) as s:
        cycle = current_cycle_id(s)
        last = s.scalars(select(DashboardDigest).where(DashboardDigest.cycle_id == cycle)
                         .order_by(DashboardDigest.id.desc()).limit(1)).first()
        cur = s.scalars(select(DashboardDigest).where(
            DashboardDigest.cycle_id == cycle,
            DashboardDigest.slot_key == slot_key(now, settings.dashboard_email_interval_min))).first()
    start = slot_start(now, settings.dashboard_email_interval_min)
    nxt = start if cur is None else start + timedelta(minutes=settings.dashboard_email_interval_min)
    return last, nxt.astimezone(settings.tz)
