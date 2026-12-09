"""Phase 12 change request: conversational chat for every role, analysis tools, charts by
reference, and the precision guard. Scripted fake LLM; no network."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy.orm import Session

from chat_helpers import IST, T1, build, settings
from cutover.engine import chat_guard
from cutover.engine.access import make_principal
from cutover.engine.chat import (
    ANALYSIS_TOOLS,
    BRIEF_TOOL,
    CM_TOOLS,
    TOOLS,
    UNVERIFIED,
    answer_question,
    build_messages,
    tools_for,
)
from llm_fakes import ScriptedChatLLM, final_turn, tool_turn


@pytest.fixture
def env(tmp_path):
    engine, ro, clock, _ = build(tmp_path)
    yield engine, ro, clock
    engine.dispose()
    ro.dispose()


def ask(env, question, llm, history=None, **who):  # noqa: ANN001, ANN003, ANN201
    engine, ro, clock = env
    with Session(engine) as s:
        p = make_principal(s, **who)
    return answer_question(question, p, ro_engine=ro, llm=llm, settings=settings(), clock=clock, history=history)


def data_of(llm, i: int = 0) -> dict:  # noqa: ANN001
    return json.loads(llm.tool_results()[i]["content"])["data"]


def names(tools: list[dict]) -> set[str]:
    return {t["name"] for t in tools}


# --- role gating ---------------------------------------------------------------------------------


def test_every_new_tool_is_strict_read_only_and_identity_free() -> None:
    forbidden = {"email", "role", "user", "viewer", "principal", "person", "assignee", "as_user"}
    for t in ANALYSIS_TOOLS + CM_TOOLS + [BRIEF_TOOL]:
        assert t["strict"] is True and t["input_schema"]["additionalProperties"] is False
        assert not forbidden & set(t["input_schema"]["properties"]), t["name"]
        assert not any(w in t["name"] for w in ("set", "update", "send", "write", "delete", "create"))


@pytest.mark.parametrize("who,extra", [
    ({"role": "Assignee", "email": T1}, set()),
    ({"role": "Workstream Lead", "stream": "Finance"}, names(ANALYSIS_TOOLS)),
    ({"role": "Leadership"}, names(ANALYSIS_TOOLS) | {"cutover_brief"}),
    ({"role": "Cutover Manager"}, names(ANALYSIS_TOOLS) | {"cutover_brief", "delay_what_if"}),
])
def test_tool_list_per_role(env, who: dict, extra: set) -> None:  # noqa: ANN001
    with Session(env[0]) as s:
        p = make_principal(s, **who)
    assert names(tools_for(p)) == names(TOOLS) | extra


def test_leadership_cannot_reach_the_cutover_manager_only_tool(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("delay_what_if", {"task_id": "A", "delay_minutes": 30})), final_turn("Sorry."))
    r = ask(env, "what if A slips 30 min?", llm, role="Leadership")
    [res] = llm.tool_results()
    assert res["is_error"] and "not available to this viewer" in res["content"]
    assert "predicted_end" not in res["content"] and "delay_what_if" not in names(llm.requests[0]["tools"])
    assert r.answer == "Sorry."


def test_cutover_manager_what_if_in_chat(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("delay_what_if", {"task_id": "C", "delay_minutes": 30})), final_turn("ok"))
    ask(env, "what if C slips?", llm, role="Cutover Manager")
    d = data_of(llm)
    assert d["task_id"] == "C" and d["delay_text"] == "0 h 30 min" and "extra_delay_text" in d


# --- analysis tools --------------------------------------------------------------------------------


def test_overdue_by_workstream_is_the_stream_column(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("overdue_by", {"dimension": "workstream"}), ("overdue_by", {"dimension": "stream"}),
                                    ("overdue_by", {"dimension": "team"})), final_turn("ok"))
    ask(env, "overdue by workstream", llm, role="Leadership")
    wk, st, team = (data_of(llm, i) for i in range(3))
    assert wk["groups"] == st["groups"] and "Stream column" in wk["dimension_means"]
    assert {g["group"]: g["overdue"] for g in wk["groups"]} == {"Finance": 3, "Basis": 1, "HR": 1}
    assert team["dimension"] == "team" and "Team column" in team["dimension_means"]


def test_workstream_lead_stays_in_their_stream(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("overdue_by", {"dimension": "stream"}),
                                    ("find_tasks", {"status_group": "all", "stream": "HR", "team": None, "phase": None,
                                                    "system": None, "owner": None, "overdue_only": False,
                                                    "critical_only": False, "sort": "plan_order", "offset": 0,
                                                    "limit": 50})),
                          final_turn("ok"))
    ask(env, "overdue by stream; and HR", llm, role="Workstream Lead", stream="Finance")
    by, hr = data_of(llm, 0), data_of(llm, 1)
    assert [g["group"] for g in by["groups"]] == ["Finance"] and by["total_overdue"] == 3
    assert hr["total_matching"] == 0


def test_find_tasks_pages(env) -> None:  # noqa: ANN001
    base = {"status_group": "all", "stream": None, "team": None, "phase": None, "system": None, "owner": None,
            "overdue_only": True, "critical_only": False, "sort": "plan_order", "limit": 2}
    llm = ScriptedChatLLM(tool_turn(("find_tasks", {**base, "offset": 0}), ("find_tasks", {**base, "offset": 4})),
                          final_turn("ok"))
    ask(env, "list overdue", llm, role="Leadership")
    p1, p3 = data_of(llm, 0), data_of(llm, 1)
    assert (p1["total_matching"], p1["returned"], p1["has_more"], p1["next_offset"]) == (5, 2, True, 2)
    assert [t["task_id"] for t in p1["tasks"]] == ["A", "B"]
    assert (p3["returned"], p3["has_more"], p3["next_offset"]) == (1, False, None)


# --- brief, follow-ups, history ----------------------------------------------------------------


def _brief_turns():  # noqa: ANN202
    def answer_with_brief(messages):  # noqa: ANN001, ANN202 - copy suggested_brief like the model is told to
        brief = json.loads(messages[-1]["content"][0]["content"])["data"]["suggested_brief"]
        return final_turn(brief) if not brief.endswith("?") else \
            tool_turn(("final_answer", {"answer": brief, "task_ids": [], "offers_choice": True}))
    return tool_turn(("cutover_brief", {})), answer_with_brief


def test_first_question_gets_the_brief_and_the_offer(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(*_brief_turns())
    r = ask(env, "How are we doing on overdue tasks?", llm, role="Leadership")
    assert r.answer.startswith("5 tasks are overdue, ") and r.answer.endswith("Would you like the list?")
    assert r.offers_choice and r.verification == "passed"
    assert "cutover_brief" in llm.requests[0]["system"] and "FIRST general status question" in llm.requests[0]["system"]


def test_follow_up_after_the_brief_gets_a_specific_answer_with_history(env) -> None:  # noqa: ANN001
    first = ask(env, "How are we doing?", ScriptedChatLLM(*_brief_turns()), role="Leadership")
    llm = ScriptedChatLLM(tool_turn(("overdue_by", {"dimension": "workstream"})),
                          lambda m: tool_turn(("make_chart", {"result_id": "r1", "chart_type": "bar", "value": "overdue"}),
                                              ("make_chart", {"result_id": "r1", "chart_type": "pie", "value": "overdue"})),
                          final_turn("Finance has 3 overdue tasks; Basis and HR have 1 each."))
    r = ask(env, "give me a bar chart and pie chart of overdue tasks by workstream", llm, role="Leadership",
            history=[("How are we doing?", first.answer)])
    assert r.answer != first.answer and r.verification == "passed"
    sent = llm.requests[0]["messages"]
    assert len(sent) == 3 and "How are we doing?" in sent[0]["content"]  # the whole conversation is replayed
    groups = data_of(llm, 0)["groups"]
    assert [c["chart_type"] for c in r.charts] == ["bar", "pie"]
    for c in r.charts:  # the values ARE the tool result, copied by code
        assert c["series"][0]["x"] == [g["group"] for g in groups]
        assert c["series"][0]["y"] == [g["overdue"] for g in groups]


def test_cutover_manager_brief_has_no_offer(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("cutover_brief", {})), final_turn("x"))
    ask(env, "status?", llm, role="Cutover Manager")
    d = data_of(llm)
    assert not d["offers_list"] and not d["suggested_brief"].endswith("?")
    assert "top 10 at once" in llm.requests[0]["system"]


def test_no_overdue_brief_is_one_sentence(env) -> None:  # noqa: ANN001
    env[2].dt = datetime(2026, 12, 5, 8, 30, tzinfo=IST)  # before any planned end
    llm = ScriptedChatLLM(tool_turn(("cutover_brief", {})), final_turn("x"))
    ask(env, "anything overdue?", llm, role="Leadership")
    d = data_of(llm)
    assert d["overdue"] == 0 and d["suggested_brief"].startswith("No tasks are overdue, and the cutover end ")
    assert d["suggested_brief"].count(".") == 1 and not d["offers_list"]


def test_history_is_the_whole_conversation() -> None:
    hist = [(f"q{i}", f"a{i}") for i in range(12)]
    msgs = build_messages("now", hist)
    assert len(msgs) == 25 and "q0" in msgs[0]["content"]


# --- charts by reference ------------------------------------------------------------------------


@pytest.mark.parametrize("call,why", [
    ({"result_id": "r9", "chart_type": "bar", "value": "overdue"}, "unknown result_id"),
    ({"result_id": "r1", "chart_type": "line", "value": "overdue"}, "cannot draw"),
    ({"result_id": "r1", "chart_type": "bar", "value": "cumulative"}, "cannot draw"),
])
def test_bad_chart_requests_are_refused(env, call: dict, why: str) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("overdue_by", {"dimension": "stream"})), tool_turn(("make_chart", call)),
                          final_turn("Sorry."))
    r = ask(env, "chart", llm, role="Leadership")
    res = llm.tool_results()[1]
    assert res["is_error"] and why in res["content"] and r.charts == []


def test_line_chart_from_the_completion_curve(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("completion_curve", {})),
                          tool_turn(("make_chart", {"result_id": "r1", "chart_type": "line", "value": "cumulative"})),
                          final_turn("Here is the curve."))
    r = ask(env, "completions over time", llm, role="Leadership")
    curve = data_of(llm, 0)
    [c] = r.charts
    assert [s["name"] for s in c["series"]] == ["planned", "actual"]
    assert c["series"][0]["y"] == [p["cumulative"] for p in curve["planned"]]


def test_show_table_copies_the_stored_result(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("overdue_tasks", {"critical_only": False})),
                          tool_turn(("show_table", {"result_id": "r1", "max_rows": 2})), final_turn("Top 2 shown."))
    r = ask(env, "list", llm, role="Cutover Manager")
    tasks = data_of(llm, 0)["tasks"]
    [t] = r.tables
    assert [row[0] for row in t["rows"]] == [x["task_id"] for x in tasks[:2]] and t["total"] == 5


# --- precision guard -------------------------------------------------------------------------------


@pytest.mark.parametrize("fabricated", ["7 tasks are overdue.", "Seven tasks are overdue.",
                                        "The cutover is 9 h 99 min late."])
def test_fabricated_numbers_are_blocked(env, fabricated: str) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("cutover_brief", {})), final_turn(fabricated), final_turn(fabricated))
    r = ask(env, "how many overdue?", llm, role="Leadership")
    assert r.answer == UNVERIFIED and r.verification == "failed" and not r.charts
    assert fabricated not in json.dumps(r.__dict__, default=str)
    fix = json.loads(llm.tool_results()[-1]["content"])["error"]
    assert fix.startswith("VERIFICATION FAILED")


def test_a_corrected_answer_passes(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(tool_turn(("cutover_brief", {})), final_turn("7 tasks are overdue."),
                          final_turn("5 tasks are overdue."))
    r = ask(env, "how many overdue?", llm, role="Leadership")
    assert r.answer == "5 tasks are overdue." and r.verification == "corrected" and r.verified


def test_numbers_must_come_from_this_question_not_earlier_answers(env) -> None:  # noqa: ANN001
    llm = ScriptedChatLLM(final_turn("Still 5 overdue."), final_turn("Still 5 overdue."))
    r = ask(env, "and now?", llm, role="Leadership", history=[("how many?", "5 tasks are overdue.")])
    assert r.answer == UNVERIFIED


def test_guard_unit_rules() -> None:
    ev = chat_guard.Evidence()
    ev.add({"total": 5, "end": "2026-12-05 16:00", "pct": 40.0, "name": "Post payments",
            "who": "tester1@example.com", "slip_text": "6 h 00 min"})
    ok = "5 tasks; ends 2026-12-05 16:00 (6 h 00 min late), 40% done; Post payments by tester1@example.com."
    assert chat_guard.check(ok, ev, known_ids=[], returned_ids=set(), known_names=["Post payments"]) == []
    bad = "Five tasks end at 17:00; Load data is with x@example.com; one of them is late."
    problems = chat_guard.check(bad, ev, known_ids=[], returned_ids=set(), known_names=["Load data"])
    assert {"number 17:00", "task name 'Load data'", "email x@example.com"} <= set(problems)
    assert any(p.startswith("number 'one'") for p in problems)
    assert chat_guard.check("No one is late.", ev, known_ids=[], returned_ids=set(), known_names=[]) == []
    assert chat_guard.number_words("twenty-five and a dozen") == [("twenty-five", "25"), ("dozen", "12")]
    assert "number 10" in chat_guard.check("Starts 10am.", ev, known_ids=[], returned_ids=set(), known_names=[])
    assert chat_guard.NUM_RE.findall("tester12 S45 at 12:30") == ["12:30"]
