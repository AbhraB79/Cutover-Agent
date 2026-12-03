"""The pure reply-handling rules (engine.handlers.decide) with a fake classifier."""

import pytest

from cutover.config import Settings
from cutover.engine.handlers import Action, ReplyIn, TaskSnap, decide
from cutover.engine.interpreter import ClassifierResult
from llm_fakes import result

P, B, OTHER, MGR, STRANGER = "p@example.com", "b@example.com", "o@example.com", "m@example.com", "x@nowhere.com"


def settings(**kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    return Settings(database_url="sqlite://", allowlist_emails=f"{P},{B},{OTHER},{MGR}", **kw)


def reply(body="DONE", sender=P, tag="T1", **kw) -> ReplyIn:
    kw.setdefault("spf", "pass")
    kw.setdefault("dkim", "pass")
    return ReplyIn(sender=sender, subject=f"Re: [CUT:{tag}]" if tag else "Re: hi", body=body, tag_task_id=tag, **kw)


def task(status="Ready - Notified", backup=B) -> TaskSnap:
    return TaskSnap(task_id="T1", name="Open client", status=status, primary_email=P, backup_email=backup)


class Spy:
    def __init__(self, res: ClassifierResult):
        self.res, self.calls = res, 0

    def __call__(self):
        self.calls += 1
        return self.res


def run(msg=None, t="default", res=None, **skw):
    spy = Spy(res or result("COMPLETED", 0.95, evidence_quote="DONE"))
    d = decide(msg or reply(), task() if t == "default" else t, settings(**skw), spy)
    return d, spy.calls


# --- checks before the LLM (it must NOT be called) -------------------------------


def test_auto_submitted_is_ignored():
    d, calls = run(reply(auto_submitted=True))
    assert d.action == Action.IGNORE and calls == 0


def test_sender_not_allowlisted_is_ignored_without_llm():
    d, calls = run(reply(sender=STRANGER))
    assert d.action == Action.IGNORE and "ALLOWLIST" in d.reason and calls == 0


def test_no_tag_escalates_unmatched():
    d, calls = run(reply(tag=None), t=None)
    assert d.action == Action.ESCALATE_UNMATCHED and "no [CUT:<ID>] tag" in d.reason and calls == 0


def test_unknown_task_escalates_unmatched():
    d, calls = run(reply(tag="NOPE"), t=None)
    assert d.action == Action.ESCALATE_UNMATCHED and "unknown task ID NOPE" in d.reason and calls == 0


def test_wrong_sender_holds_without_llm():
    d, calls = run(reply(sender=OTHER))
    assert d.action == Action.HOLD and "not the primary or backup" in d.reason and calls == 0


def test_backup_may_report():
    d, calls = run(reply(sender=B))
    assert d.action == Action.COMPLETE and calls == 1


def test_sender_match_is_case_insensitive():
    d, _ = run(reply(sender="P@Example.COM"))
    assert d.action == Action.COMPLETE


def test_manager_mail_is_recorded_only():
    assert run(reply(sender=MGR))[0].action == Action.NO_ACTION
    assert run(reply(sender=MGR, tag=None), t=None)[0].action == Action.NO_ACTION


def test_manager_who_is_also_assignee_counts_as_assignee():
    d, _ = run(reply(sender=P), cutover_manager_email=P)
    assert d.action == Action.COMPLETE


@pytest.mark.parametrize("status", ["On Hold - Manager", "Completed", "completed "])
def test_on_hold_or_completed_takes_no_action(status):
    d, calls = run(t=task(status=status))
    assert d.action == Action.NO_ACTION and calls == 0


def test_not_started_task_holds():
    d, calls = run(t=task(status="Not Started"))
    assert d.action == Action.HOLD and "not ready" in d.reason and calls == 0


@pytest.mark.parametrize("status", ["Ready - Notified", "In Progress", "Blocked"])
def test_actionable_statuses_call_llm(status):
    d, calls = run(t=task(status=status))
    assert d.action == Action.COMPLETE and calls == 1


# --- after the LLM ------------------------------------------------------------------


def test_api_failure_holds():
    d, _ = run(res=ClassifierResult(error="RateLimitError (HTTP 429)"))
    assert d.action == Action.HOLD and "429" in d.reason


def test_completed_needs_threshold_boundary():
    assert run(res=result("COMPLETED", 0.80, evidence_quote="DONE"))[0].action == Action.COMPLETE
    d, _ = run(res=result("COMPLETED", 0.79, evidence_quote="DONE"))
    assert d.action == Action.HOLD and "confidence 0.79 < 0.80" in d.reason


def test_completed_needs_evidence_in_reply():
    d, _ = run(reply(body="ok"), res=result("COMPLETED", 0.99, evidence_quote="all tasks finished"))
    assert d.action == Action.HOLD and "evidence not found" in d.reason and d.evidence_ok is False


@pytest.mark.parametrize("spf,dkim", [("fail", "pass"), ("pass", None), (None, None)])
def test_completed_needs_spf_and_dkim(spf, dkim):
    d, _ = run(reply(spf=spf, dkim=dkim))
    assert d.action == Action.HOLD and "authentication" in d.reason


def test_blocked_is_never_completed_even_with_low_confidence():
    d, _ = run(res=result("BLOCKED", 0.3, evidence_quote="DONE"))
    assert d.action == Action.BLOCK


def test_unavailable_hands_over_to_backup():
    assert run(res=result("UNAVAILABLE", 0.9, evidence_quote="DONE"))[0].action == Action.HANDOVER_BACKUP


def test_unavailable_without_backup_holds():
    d, _ = run(t=task(backup=None), res=result("UNAVAILABLE", 0.9, evidence_quote="DONE"))
    assert d.action == Action.HOLD and "no backup" in d.reason


def test_unavailable_backup_holds():
    d, _ = run(reply(sender=B), res=result("UNAVAILABLE", 0.9, evidence_quote="DONE"))
    assert d.action == Action.HOLD and "backup assignee is unavailable" in d.reason


def test_unavailable_low_confidence_holds():
    assert run(res=result("UNAVAILABLE", 0.5, evidence_quote="DONE"))[0].action == Action.HOLD


def test_progress_update():
    assert run(res=result("PROGRESS_UPDATE", 0.9, evidence_quote="DONE"))[0].action == Action.PROGRESS
    assert run(res=result("PROGRESS_UPDATE", 0.6, evidence_quote="DONE"))[0].action == Action.HOLD


@pytest.mark.parametrize("intent", ["QUESTION", "UNCLEAR"])
def test_question_and_unclear_hold(intent):
    d, _ = run(res=result(intent, 0.99, evidence_quote="DONE"))
    assert d.action == Action.HOLD


def test_threshold_comes_from_settings():
    d, _ = run(res=result("COMPLETED", 0.85, evidence_quote="DONE"), confidence_threshold=0.9)
    assert d.action == Action.HOLD


# --- Phase 3b: out-of-office auto-replies (FR-04), decided by code -------------------


def ooo(sender=P, **kw) -> ReplyIn:
    return reply("I am out of office until Monday", sender=sender, auto_submitted=True, auto_kind="auto_reply", **kw)


def test_ooo_from_primary_hands_over_to_backup_without_llm():
    d, calls = run(ooo())
    assert d.action == Action.HANDOVER_BACKUP and d.intent == "UNAVAILABLE" and "FR-04" in d.reason
    assert calls == 0 and d.result is None


def test_ooo_without_backup_holds():
    d, calls = run(ooo(), t=task(backup=None))
    assert d.action == Action.HOLD and "no (other) backup" in d.reason and calls == 0


def test_ooo_when_backup_already_asked_does_nothing_new():
    t = TaskSnap(task_id="T1", name="x", status="Ready - Notified", primary_email=P, backup_email=B,
                 backup_already_asked=True)
    d, calls = run(ooo(), t=t)
    assert d.action == Action.NO_ACTION and "already asked" in d.reason and calls == 0


def test_ooo_from_backup_holds():
    d, calls = run(ooo(sender=B))
    assert d.action == Action.HOLD and "backup assignee" in d.reason and calls == 0


@pytest.mark.parametrize("status", ["Not Started", "Completed", "On Hold - Manager"])
def test_ooo_on_a_task_that_is_not_actionable_changes_nothing(status):
    d, calls = run(ooo(), t=task(status=status))
    assert d.action == Action.NO_ACTION and calls == 0


def test_ooo_from_non_assignee_or_stranger_is_ignored():
    assert run(ooo(sender=OTHER))[0].action == Action.IGNORE
    d, calls = run(ooo(sender=STRANGER))
    assert d.action == Action.IGNORE and "ALLOWLIST" in d.reason and calls == 0


def test_ooo_without_task_is_ignored_not_escalated():
    d, calls = run(ooo(tag="NOPE"), t=None)
    assert d.action == Action.IGNORE and calls == 0


def test_other_automatic_mail_is_still_ignored():
    d, calls = run(reply(auto_submitted=True, auto_kind="auto_generated"))
    assert d.action == Action.IGNORE and calls == 0
