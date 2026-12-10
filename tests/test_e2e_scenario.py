"""Phase 9: full end-to-end cutover on a GENERATED plan, driven by the real agent tick()
with time travel, until every task is completed.

Plan: 4 streams x 7 tasks (+ cross-stream dependencies), no dates (CUTOVER_START anchors
it), a People sheet with managers, Workstream Leads (none for 'Data'), a second Cutover
Manager and Leadership. People act like people: they reply DONE when the work is done,
one task is BLOCKED and released by the Cutover Manager, one reply comes from the wrong
sender (On Hold -> override), one assignee stays silent for hours (full escalation ladder
+ FR-14 chat). On the way: global pause, an agent restart, a plan edit picked up by the
reload, and the scheduled dashboard emails.

Invariants checked at the end: everything completed, no duplicate notification / chat /
digest, nothing sent while paused, nothing to a non-allow-listed address, every status
change audited, no failed loop step, the forecast is complete.
"""

import os
import time
from collections import Counter
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_mock import MockMailProvider, simulate_reply
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import (
    ChatPost,
    DashboardDigest,
    Event,
    Followup,
    Message,
    Notification,
    Task,
    init_db,
    make_engine,
    set_paused,
    to_naive_utc,
)
from cutover.engine.task_repo import compute_forecast, override_status
from llm_fakes import result
from plan_helpers import FixedClock, write_plan
from test_followup_runner import at

STREAMS = {"Basis": "basis", "Finance": "fin", "Supply": "sup", "Data": "data"}
MGR, CM2, BOSS, INTRUDER = "manager@example.com", "cm2@example.com", "boss@example.com", "intruder@example.com"
SILENT, BLOCKER, WRONG = "Supply-03", "Finance-04", "Data-02"
DURATION = {1: "30m", 2: "1h", 3: "45m", 4: "1h", 5: "30m", 6: "1h", 7: "30m"}


def person(stream_key, role):
    return f"{stream_key}.{role}@example.com"


def generate_plan():
    rows, people = [], []
    cross = {"Finance-01": "Basis-03", "Supply-01": "Basis-02", "Data-01": "Finance-02,Supply-02",
             "Data-07": "Basis-07,Finance-07,Supply-07"}
    for stream, key in STREAMS.items():
        for n in range(1, 8):
            tid = f"{stream}-{n:02d}"
            preds = [f"{stream}-{n - 1:02d}"] if n > 1 else []
            preds += [p for p in cross.get(tid, "").split(",") if p]
            rows.append({"Task ID": tid, "Task Name": f"{stream} step {n}", "Stream": stream,
                         "Cutover Phase": "Tech Cutover", "Duration": DURATION[n],
                         "Predecessors": ",".join(preds) or None, "Primary Email": person(key, "a"),
                         "Backup Email": person(key, "b"), "Assigned To": "x", "Status": "Not Started"})
        people += [{"email": person(key, "a"), "name": f"{stream} assignee", "manager_email": person(key, "m")},
                   {"email": person(key, "b"), "name": f"{stream} backup", "manager_email": person(key, "m")},
                   {"email": person(key, "m"), "name": f"{stream} manager"}]
        if stream != "Data":
            people.append({"email": person(key, "lead"), "name": f"{stream} lead", "role": "Workstream Lead",
                           "stream": stream})
    people += [{"email": CM2, "name": "Second CM", "role": "Cutover Manager"},
               {"email": BOSS, "name": "Boss", "role": "Leadership"}]
    return rows, people


def everyone(people):
    return sorted({p["email"] for p in people} | {MGR, INTRUDER})


class RuleLLM:
    """Stands in for the classifier: deterministic intents from the reply's first word."""

    calls = 0

    def classify_reply(self, *, task_id, task_name, subject, body):  # noqa: ANN001
        RuleLLM.calls += 1
        if body.startswith("DONE"):
            return result("COMPLETED", evidence_quote="DONE")
        if body.startswith("BLOCKED"):
            return result("BLOCKED", evidence_quote="BLOCKED", issue_description="interface down")
        return result("UNCLEAR", confidence=0.3, evidence_quote=body[:5])


def age(path):
    t = time.time() - 60
    os.utime(path, (t, t))


def test_full_cutover_with_time_travel(tmp_path):
    rows, people = generate_plan()
    path = write_plan(tmp_path / "plan.xlsx", rows, people=people)
    age(path)
    s = Settings(database_url="sqlite://", allowlist_emails=",".join(everyone(people)),
                 cutover_manager_email=MGR, cutover_start="2026-12-05T08:00", dashboard_email_interval_min=120)
    db_url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    engine = make_engine(db_url)
    init_db(engine)
    clock = FixedClock(at(7, 45))
    plan = ExcelPlanSource(path)

    def agent(e):
        return dict(mailer=MockMailProvider(e, clock), llm=RuleLLM(), plan_source=plan, chat=MockChatProvider(e, clock))

    parts = agent(engine)
    done: dict[str, str] = {}  # task -> what the "people" did last
    pause_window = (at(10), at(11))
    loop = 0
    while clock.dt < at(8, day=7):
        loop += 1
        tick(engine, clock, s, loop, **parts)

        # --- scripted events -----------------------------------------------------------
        if clock.dt == pause_window[0]:
            with Session(engine) as ses, ses.begin():
                set_paused(ses, True, actor="manager", reason="war room", sim_utc=to_naive_utc(clock.dt))
        if clock.dt == pause_window[1]:
            with Session(engine) as ses, ses.begin():
                set_paused(ses, False, actor="manager", reason="go", sim_utc=to_naive_utc(clock.dt))
        if clock.dt == at(12):  # container restart: new engine, new providers
            engine.dispose()
            engine = make_engine(db_url)
            parts = agent(engine)
        if clock.dt == at(13):  # someone edits the plan: a later task gets a new name
            rows2 = [dict(r, **({"Task Name": "Data step 7 (renamed)"} if r["Task ID"] == "Data-07" else {}))
                     for r in rows]
            write_plan(path, rows2, people=people)
            age(path)

        # --- people act ---------------------------------------------------------------
        with Session(engine) as ses:
            open_tasks = list(ses.scalars(select(Task).where(Task.ready_notified_sim_utc.is_not(None),
                                                             Task.status != "Completed")))
        for t in open_tasks:
            since = to_naive_utc(clock.dt) - t.ready_notified_sim_utc  # both simulated UTC
            work = timedelta(minutes=t.duration_min)
            state = done.get(t.task_id)
            if t.task_id == SILENT:
                if state is None and since >= work + timedelta(hours=4):
                    simulate_reply(engine, clock, t.task_id, t.primary_email, "DONE finally")
                    done[t.task_id] = "done"
            elif t.task_id == BLOCKER:
                if state is None and since >= work:
                    simulate_reply(engine, clock, t.task_id, t.primary_email, "BLOCKED: interface IF-12 down")
                    done[t.task_id] = "blocked"
                elif state == "blocked" and since >= work + timedelta(hours=1) and t.status == "Blocked":
                    override_status(engine, plan, t.task_id, "In Progress", "interface fixed", actor="manager",
                                    clock=clock, settings=s)
                    done[t.task_id] = "released"
                elif state == "released" and since >= work + timedelta(hours=1, minutes=30):
                    simulate_reply(engine, clock, t.task_id, t.primary_email, "DONE after the fix")
                    done[t.task_id] = "done"
            elif t.task_id == WRONG:
                if state is None and since >= work:
                    simulate_reply(engine, clock, t.task_id, INTRUDER, "DONE (says someone else)")
                    done[t.task_id] = "wrong"
                elif state == "wrong" and t.status == "On Hold - Manager":
                    override_status(engine, plan, t.task_id, "Completed", "confirmed by phone", actor="manager",
                                    clock=clock, settings=s)
                    done[t.task_id] = "done"
            elif state is None and since >= work:
                simulate_reply(engine, clock, t.task_id, t.primary_email, "DONE")
                done[t.task_id] = "done"

        with Session(engine) as ses:
            if ses.scalar(select(func.count()).select_from(Task).where(Task.status != "Completed")) == 0:
                break
        clock.dt += timedelta(minutes=15)

    # --- invariants ---------------------------------------------------------------------
    with Session(engine) as ses:
        tasks = {t.task_id: t for t in ses.scalars(select(Task))}
        notes = list(ses.scalars(select(Notification)))
        out = list(ses.scalars(select(Message).where(Message.direction == "out")))
        chats = list(ses.scalars(select(ChatPost)))
        digests = list(ses.scalars(select(DashboardDigest)))
        events = list(ses.scalars(select(Event)))
        steps = list(ses.scalars(select(Followup).where(Followup.task_id == SILENT)))
        fc = compute_forecast(ses, clock.dt, s)

    assert len(tasks) == 28 and all(t.status == "Completed" for t in tasks.values()), \
        {k: t.status for k, t in tasks.items() if t.status != "Completed"}
    assert clock.dt < at(8, day=7)  # finished well before the time limit

    ready = Counter(n.task_id for n in notes if n.kind == "ready")
    assert set(ready.values()) == {1} and len(ready) == 28  # exactly one ready email per task
    keys = Counter((n.task_id, n.kind, n.recipient, n.sequence) for n in notes)
    assert max(keys.values()) == 1
    assert max(Counter((c.task_id, c.episode) for c in chats).values()) == 1
    assert len({d.slot_key for d in digests}) == len(digests) >= 2

    allowed = set(s.allowlist_emails)
    assert all(m.to_addr in allowed for m in out)
    lo, hi = (to_naive_utc(x) for x in pause_window)
    assert not [m for m in out if lo < m.sim_utc < hi], "nothing may leave while paused"

    # the silent assignee climbed the whole ladder and got the FR-14 chat
    assert [f.step for f in steps][-4:] == ["backup", "workstream_lead", "manager", "leadership"]
    assert any(c.task_id == SILENT and c.state == "sent" for c in chats)
    assert tasks[BLOCKER].actual_start_utc is not None  # set by the override to In Progress

    by_type = Counter(e.event_type for e in events)
    assert by_type["step_failed"] == 0
    assert by_type["plan_reloaded"] >= 2 and by_type["plan_reload_failed"] == 0
    assert tasks["Data-07"].name == "Data step 7 (renamed)"
    changed = {e.entity_id for e in events if e.event_type in ("task_status_changed", "task_status_override")}
    assert changed == set(tasks)  # every task's status changes are in the audit trail
    assert fc.available and not fc.cannot_forecast
    assert any(e.event_type == "forecast_slip_detected" for e in events)
    engine.dispose()
