"""TEST-ONLY tool tools/reset_test_state (offline fallback of the Test lab reset): guards, backups,
a new test cycle (nothing deleted, audit events only grow), plan Excel reset."""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl
import pytest
import sqlalchemy as sa
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import CLOCK_OFFSET_KEY
from cutover.config import Settings
from cutover.db import (
    AppState,
    ChatPost,
    DashboardDigest,
    Event,
    Followup,
    Interpretation,
    MailboxCursor,
    Message,
    MockChat,
    MockChatMessage,
    Notification,
    Person,
    PlanImport,
    SupportTeam,
    Task,
    TaskDep,
    TestCycle,
    current_cycle_id,
    get_state,
    init_db,
    is_paused,
    make_engine,
    set_paused,
    set_state,
    utcnow_naive,
)
from cutover.db import CYCLE_MODELS
from cutover.engine.dashboard_email import send_digest
from cutover.engine.handlers import process_replies
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from cutover.tools import reset_test_state as tool
from cutover.tools.reset_test_state import strip_agent_notes
from llm_fakes import FakeLLM, result
from plan_helpers import FixedClock, write_plan

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=IST)
T1, T2, MGR = "tester1@example.com", "tester2@example.com", "manager@example.com"
SIM = datetime(2026, 12, 5, 4, 30)
OLD_FLAG = "--i-know-this-is-poc"  # removed in Phase 11: the CLI has the Test lab's refusals, no override
RUNTIME = (Interpretation, Notification, Followup, Message, MockChatMessage, MockChat, ChatPost, DashboardDigest,
           MailboxCursor)


def row(task_id, name, email, backup=None, preds=None, start=None, comments=None):
    return {"Task ID": task_id, "Task Name": name, "System Details": "S4 PNE", "Cutover Phase": "Tech Cutover",
            "Stream": "Basis", "Primary Email": email, "Backup Email": backup, "Assigned To": "Asha",
            "Predecessors": preds, "Start Date": start, "Start Time": "08:00" if start else None,
            "Duration": "2h", "Status": "Not Started", "% Complete": 0, "Comments": comments}


def cfg(tmp_path, plan, **kw) -> Settings:
    base = {"database_url": f"sqlite:///{tmp_path / 'db.sqlite'}", "plan_path": str(plan),
            "allowlist_emails": f"{T1},{T2},{MGR}", "cutover_manager_email": MGR}
    return Settings(**{**base, **kw})


def run(settings, tmp_path, *argv):
    return tool.main(["--dest", str(tmp_path / "backups"), *argv], settings=settings)


def count(engine, model) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(model))


@pytest.fixture
def used(tmp_path):
    """A rehearsal that left state everywhere: replies, notes written to the plan, digests,
    follow-ups, mock Teams, IMAP cursor, clock offset, forecast alert state."""
    plan = write_plan(tmp_path / "plan.xlsx", [
        row("A", "Open client", T1, backup=T2, start=datetime(2026, 12, 5), comments="Coordinate with Basis"),
        row("B", "Load data", T2, preds="A"),
        row("C", "Post payments", T1, start=datetime(2026, 12, 5)),
    ], people=[{"email": T1, "name": "Asha", "role": "Assignee"}])
    settings = cfg(tmp_path, plan)
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(NOW)
    source = ExcelPlanSource(plan)
    run_import(engine, source, settings, clock, actor="test")
    mock = MockMailProvider(engine, clock)
    notify_ready(engine, mock, settings, clock)
    mock.inject_inbound(from_addr=T1, subject="Re: [PoC] [CUT:A] Action required", body="DONE, client open")
    process_replies(engine, mock, FakeLLM(result("COMPLETED", 0.97, evidence_quote="DONE")), settings, clock, source)
    send_digest(engine, mock, settings, clock, manual=True)
    now = utcnow_naive()
    with Session(engine) as s, s.begin():
        s.add(Followup(task_id="C", episode=0, step="reminder", number=1, due_sim_utc=SIM, fired_sim_utc=SIM,
                       recipient=T1, outcome="sent", real_utc=now))
        s.add(MockChat(chat_id="chat-1", topic="Overdue C", members_json="[]", task_id="C", external_key="k1",
                       real_utc=now, sim_utc=SIM))
        s.add(MockChatMessage(message_id="m-1", chat_id="chat-1", body="overdue", real_utc=now, sim_utc=SIM))
        s.add(ChatPost(task_id="C", episode=0, kind="overdue_chat", members_json="[]", state="sent",
                       provider="mock", sim_utc=SIM, created_utc=now, updated_utc=now))
        s.add(MailboxCursor(folder="cutover-poc", uidvalidity=7, last_uid=42, updated_utc=now))
        set_state(s, CLOCK_OFFSET_KEY, str(timedelta(hours=2).total_seconds()))
        set_state(s, "forecast_slip_alerted", "true")
    with Session(engine) as s:
        a = s.get(Task, "A")
        assert a.status == "Completed" and "agent]" in a.comments and a.actual_end_utc is not None
    assert ExcelPlanSource(plan).load_tasks()  # still a valid plan
    yield engine, settings, plan
    engine.dispose()


def excel_rows(plan) -> dict[str, dict]:
    wb = openpyxl.load_workbook(plan)
    ws = wb.active
    header = [c.value for c in ws[1]]
    out = {r[header.index("Task ID")]: dict(zip(header, r, strict=True))
           for r in ws.iter_rows(min_row=2, values_only=True) if r[header.index("Task ID")]}
    wb.close()
    return out


# --- happy path ------------------------------------------------------------------------------


def test_reset_starts_a_new_cycle_and_keeps_everything_else(used, tmp_path, capsys):
    engine, settings, plan = used
    with Session(engine) as s:
        kept_before = {m.__tablename__: s.scalar(select(func.count()).select_from(m))
                       for m in (Person, SupportTeam, TaskDep, PlanImport, Task)}
        runtime_before = {m.__tablename__: s.scalar(select(func.count()).select_from(m)) for m in RUNTIME}
        events_before = list(s.scalars(select(Event.id).order_by(Event.id)))
        version = s.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert all(s.scalar(select(func.count()).select_from(m)) for m in (Interpretation, Notification, Message,
                                                                           DashboardDigest, Followup, MockChat))

    assert run(settings, tmp_path) == 0
    out = capsys.readouterr().out

    with Session(engine) as s:
        # the old rehearsal is kept (shown as "Old test"), incl. the IMAP cursor; the new cycle is empty
        assert {m.__tablename__: s.scalar(select(func.count()).select_from(m)) for m in RUNTIME} == runtime_before
        assert current_cycle_id(s) == 2 and s.get(TestCycle, 1).state == "old"
        for m in CYCLE_MODELS:
            assert s.scalar(select(func.count()).select_from(m).where(m.cycle_id == 2)) == 0, m.__tablename__
        events = list(s.scalars(select(Event).order_by(Event.id)))
        assert [e.id for e in events[:-1]] == events_before  # nothing deleted ...
        ev = events[-1]  # ... and exactly one added
        assert (ev.event_type, ev.actor) == ("test_cycle_started", "reset_test_state")
        after = json.loads(ev.after_json)
        assert after["cycle"] == 2 and after["db_backup"].startswith("reset-") and after["plan_backup"].startswith("reset-")
        for t in s.scalars(select(Task)):
            assert (t.status, t.percent_complete, t.actual_start_utc, t.actual_end_utc,
                    t.ready_notified_sim_utc, t.followup_episode) == ("Not Started", 0.0, None, None, None, 0)
        assert s.get(Task, "A").comments == "Coordinate with Basis"
        assert {m.__tablename__: s.scalar(select(func.count()).select_from(m))
                for m in (Person, SupportTeam, TaskDep, PlanImport, Task)} == kept_before
        assert s.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == version
        assert float(get_state(s, CLOCK_OFFSET_KEY)) == 0
        assert get_state(s, "forecast_slip_alerted") is None
    assert "new test cycle 2" in out and "none deleted" in out and "clock offset" in out


def test_cli_reset_never_deletes_events(used, tmp_path):
    engine, settings, _ = used
    for _ in range(2):
        with Session(engine) as s:
            before = list(s.scalars(select(Event.id).order_by(Event.id)))
        assert run(settings, tmp_path) == 0
        with Session(engine) as s:
            after = list(s.scalars(select(Event.id).order_by(Event.id)))
        assert after[:len(before)] == before and len(after) == len(before) + 1


def test_backup_failure_changes_nothing_and_never_raises_systemexit(used, tmp_path, monkeypatch, capsys):
    engine, settings, plan = used

    def disk_full(*a, **kw):
        raise SystemExit("disk full")

    monkeypatch.setattr("cutover.engine.test_lab.backup", disk_full)
    before = _fingerprint(engine, plan)
    assert run(settings, tmp_path) == 1
    assert "nothing changed" in capsys.readouterr().out
    assert _fingerprint(engine, plan) == before
    with Session(engine) as s:
        assert current_cycle_id(s) == 1


def test_plan_excel_reset_keeps_plan_comments_and_dates(used, tmp_path):
    engine, settings, plan = used
    before = excel_rows(plan)
    assert before["A"]["Status"] == "Completed" and "agent]" in before["A"]["Comments"]
    assert run(settings, tmp_path) == 0
    after = excel_rows(plan)
    for tid, r in after.items():
        assert (r["Status"], r["% Complete"]) == ("Not Started", 0), tid
        assert r["Start Date"] == before[tid]["Start Date"] and r["Start Time"] == before[tid]["Start Time"]
    assert after["A"]["Comments"] == "Coordinate with Basis"
    # The plan watcher treats it as our own write: no re-import
    assert check_plan_file(engine, settings, FixedClock(NOW), path=plan) is None


def test_pause_flag_is_left_alone(used, tmp_path, capsys):
    engine, settings, _ = used
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="hold", sim_utc=SIM)
    assert run(settings, tmp_path) == 0
    with Session(engine) as s:
        assert is_paused(s)
    assert "PAUSED" in capsys.readouterr().out


def test_backups_are_written_first_and_complete(used, tmp_path):
    engine, settings, plan = used
    plan_bytes = plan.read_bytes()
    dest = tmp_path / "backups"
    dest.mkdir()
    (dest / "cutover-20260101T000000Z.db").write_bytes(b"older regular backup")
    with Session(engine) as s:
        events_before = s.scalar(select(func.count()).select_from(Event))
    assert run(settings, tmp_path) == 0
    [db_copy] = dest.glob("reset-*.db")
    [plan_copy] = dest.glob("reset-*-plan.xlsx")
    assert plan_copy.read_bytes() == plan_bytes
    con = sqlite3.connect(db_copy)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
    finally:
        con.close()
    assert (dest / "cutover-20260101T000000Z.db").exists()  # regular backups are never pruned
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        ["cutover-20260101T000000Z.db", db_copy.name, plan_copy.name])  # no stray -wal / -shm / .tmp


def test_never_touches_mail(used, tmp_path, monkeypatch):
    import imaplib
    import smtplib

    def boom(*a, **kw):
        raise AssertionError("reset_test_state must never open a mailbox")

    for mod, name in ((smtplib, "SMTP"), (smtplib, "SMTP_SSL"), (imaplib, "IMAP4_SSL"), (imaplib, "IMAP4")):
        monkeypatch.setattr(mod, name, boom)
    engine, settings, _ = used
    assert run(settings, tmp_path) == 0


def test_excel_failure_after_db_reset_reports_backups(used, tmp_path, monkeypatch, capsys):
    engine, settings, _ = used

    def locked(self, changes):
        raise PermissionError("file is open in Excel")

    monkeypatch.setattr(ExcelPlanSource, "update_tasks", locked)
    assert run(settings, tmp_path) == 1
    out = capsys.readouterr().out
    assert "database was reset but the plan Excel was not" in out and "reset-" in out


def test_sample_plan_rows(tmp_path, sample_copy):
    """The real sample: all 65 Task-ID rows reset; the row without an ID is left alone."""
    settings = cfg(tmp_path, sample_copy)
    engine = make_engine(settings.database_url)
    init_db(engine)
    run_import(engine, ExcelPlanSource(sample_copy), settings, FixedClock(NOW), actor="test")
    ExcelPlanSource(sample_copy).update_task("TS-Basis-001", {"status": "Completed", "percent_complete": 100})
    wb = openpyxl.load_workbook(sample_copy)
    before = [[c.value for c in r] for r in wb.active.iter_rows()]
    wb.close()

    assert run(settings, tmp_path) == 0
    wb = openpyxl.load_workbook(sample_copy)
    ws = wb.active
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    wb.close()
    header_idx = next(i for i, r in enumerate(rows) if "Task ID" in r)
    h = rows[header_idx]
    tid, status = h.index("Task ID"), h.index("Status")
    task_rows = [r for r in rows[header_idx + 1:] if r[tid]]
    assert len(task_rows) == 65 and all(r[status] == "Not Started" for r in task_rows)
    changed = [i for i, (a, b) in enumerate(zip(before, rows, strict=True)) if a != b]
    assert all(rows[i][tid] for i in changed)  # only Task-ID rows were touched
    engine.dispose()


def test_strip_agent_notes():
    assert strip_agent_notes("Plan note\n[2026-12-05 10:00 agent] COMPLETED per reply") == "Plan note"
    assert strip_agent_notes("[2026-12-05 10:00 agent] x") is None
    assert strip_agent_notes("[2026-12-05 10:00 manager] kept\nok") == "[2026-12-05 10:00 manager] kept\nok"
    assert strip_agent_notes(None) is None


# --- refusals: nothing changed, nothing backed up ----------------------------------------------------


def _fingerprint(engine, plan) -> tuple:
    with Session(engine) as s:
        counts = tuple(s.scalar(select(func.count()).select_from(m)) for m in (*RUNTIME, Event))
        statuses = tuple(s.scalars(select(Task.status).order_by(Task.task_id)))
    return counts, statuses, plan.read_bytes()


@pytest.mark.parametrize(("update", "match"), [
    ({"dry_run": False}, "DRY_RUN is false"),
    ({"mail_provider": "imap_smtp"}, "MAIL_PROVIDER=imap_smtp"),
    ({"chat_provider": "teams"}, "CHAT_PROVIDER=teams"),
])
def test_refuses_real_settings(used, tmp_path, capsys, update, match):
    engine, settings, plan = used
    before = _fingerprint(engine, plan)
    assert run(settings.model_copy(update=update), tmp_path) == 2
    out = capsys.readouterr().out
    assert match in out and OLD_FLAG not in out
    assert _fingerprint(engine, plan) == before and not (tmp_path / "backups").exists()


def test_refuses_real_settings_even_with_the_old_flag(used, tmp_path):
    engine, settings, plan = used
    before = _fingerprint(engine, plan)
    s = settings.model_copy(update={"dry_run": False, "mail_provider": "imap_smtp", "chat_provider": "teams"})
    with pytest.raises(SystemExit) as exc:  # argparse: unknown option
        run(s, tmp_path, OLD_FLAG)
    assert exc.value.code == 2
    assert _fingerprint(engine, plan) == before and not (tmp_path / "backups").exists()


def test_refuses_while_an_agent_holds_the_lease_unless_forced(used, tmp_path, capsys):
    from cutover.agent.lease import acquire

    engine, settings, plan = used
    acquire(engine, "agent-1", 90)
    before = _fingerprint(engine, plan)
    assert run(settings, tmp_path) == 2 and "agent is running" in capsys.readouterr().out
    assert _fingerprint(engine, plan) == before and not (tmp_path / "backups").exists()
    assert run(settings, tmp_path, "--force") == 0
    with Session(engine) as s:  # the lease itself is kept
        assert s.get(AppState, "agent_lease") is not None


def test_refuses_postgresql_and_missing_files(tmp_path, capsys, sample_copy):
    pg = cfg(tmp_path, sample_copy, database_url="postgresql://u:p@db/cutover")
    assert run(pg, tmp_path) == 2 and "SQLite" in capsys.readouterr().out
    assert run(cfg(tmp_path, sample_copy), tmp_path) == 2  # database file does not exist
    assert "database not found" in capsys.readouterr().out
    engine = make_engine(cfg(tmp_path, sample_copy).database_url)
    init_db(engine)
    engine.dispose()
    assert run(cfg(tmp_path, tmp_path / "missing.xlsx"), tmp_path) == 2
    assert "plan file not found" in capsys.readouterr().out
    assert not (tmp_path / "backups").exists()


def test_no_env_file_is_read(used, tmp_path, monkeypatch):
    """Settings come from the environment only: an .env next to the tool is ignored."""
    real_open = Path.open

    def guarded(self, *a, **kw):
        assert self.name != ".env", ".env must never be opened"
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", guarded)
    _, settings, _ = used
    assert run(settings, tmp_path) == 0
