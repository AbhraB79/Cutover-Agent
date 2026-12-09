"""fix-chat-paging-table: task lists are tables built by code on EVERY turn, paging goes through page_list with
the position kept by code, every table has a footer, and the answer text never repeats the list.
Fake LLM, no network. The precision guard is unchanged."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

import cutover.adapters.llm as llm_mod
from chat_helpers import NOW, T1, build, settings
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import get_settings
from cutover.db import init_db, make_engine, make_readonly_engine
from cutover.engine.access import make_principal
from cutover.engine.chat import MAX_LIST, TABLE_COLUMNS, UNVERIFIED, answer_question, drop_task_details, list_footer
from cutover.engine.plan_store import run_import
from cutover.ui.chat_table import CHAR_PX, PAD_PX, column_widths
from llm_fakes import ScriptedChatLLM, final_turn, tool_turn
from plan_helpers import FixedClock, write_plan
from ui_helpers import manager

N = 62
OWNER = "a.very.long.owner.mailbox.name@cutover-client-example.com"
PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "chat.py")


def tid(i: int) -> str:
    return f"OD-{i:03d}"


@pytest.fixture
def many(tmp_path):
    """62 overdue tasks at NOW (12:00), OD-001 the most late; the owner is a long email (no Assigned To)."""
    rows = [{"Task ID": tid(i), "Task Name": f"Overdue task {i}", "System Details": "S4", "Cutover Phase": "Go-Live",
             "Stream": "Finance", "Primary Email": OWNER, "Assigned To": None,
             "Start Date": datetime(2026, 12, 5), "Start Time": f"{6 + i // 60:02d}:{i % 60:02d}", "Duration": "2h",
             "Status": "Not Started"} for i in range(1, N + 1)]
    plan = write_plan(tmp_path / "plan.xlsx", rows)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    run_import(engine, ExcelPlanSource(plan), settings(), FixedClock(NOW), actor="test")
    ro = make_readonly_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    yield engine, ro
    engine.dispose()
    ro.dispose()


def ask(env, llm, question="q", *, cursor=None, role="Cutover Manager", **who):  # noqa: ANN001, ANN003, ANN201
    engine, ro = env
    with Session(engine) as s:
        p = make_principal(s, role=role, **who)
    return answer_question(question, p, ro_engine=ro, llm=llm, settings=settings(), clock=FixedClock(NOW),
                           list_cursor=cursor)


def ids(table: dict) -> list[str]:
    return [row[0] for row in table["rows"]]


def page(env, call, cursor, answer="Here they are."):  # noqa: ANN001, ANN201
    return ask(env, ScriptedChatLLM(tool_turn(call), final_turn(answer)), cursor=cursor)


# --- the paging sequence ----------------------------------------------------------------------------------------


def test_paging_sequence_with_a_footer_on_every_table(many):
    first = ask(many, ScriptedChatLLM(tool_turn(("cutover_brief", {}), ("overdue_tasks", {"critical_only": False,
                                                                                         "limit": 10})),
                                      final_turn("Here is where the cutover stands.")), "how is the cutover going")
    [t1] = first.tables
    assert ids(t1) == [tid(i) for i in range(1, 11)] and t1["columns"] == TABLE_COLUMNS
    assert t1["footer"] == "Showing 1-10 of 62. Ask for more to see the rest."

    steps = [  # (page_list call, expected rows, expected footer)
        ({"direction": "next", "count": 10}, range(11, 21), "Showing 11-20 of 62. Ask for more to see the rest."),
        ({"direction": "next", "count": 5}, range(21, 26), "Showing 21-25 of 62. Ask for more to see the rest."),
        ({"direction": "previous", "count": None}, range(16, 21), "Showing 16-20 of 62. Ask for more to see the rest."),
        ({"direction": "rest", "count": None}, range(21, 63), "Showing 21-62 of 62. That is all 62."),
        ({"direction": "all", "count": None}, range(1, 51),
         "Showing 1-50 of 62. 12 more remain: ask for more to see them."),
        ({"direction": "next", "count": None}, range(51, 63), "Showing 51-62 of 62. That is all 62."),
    ]
    cursor = first.list_cursor
    for call, expected, footer in steps:
        r = page(many, ("page_list", call), cursor)
        [t] = r.tables
        assert ids(t) == [tid(i) for i in expected], call
        assert t["footer"] == footer, call
        assert t["columns"] == TABLE_COLUMNS and len(t["rows"]) <= MAX_LIST
        assert r.answer == "Here they are." and r.task_ids == []
        cursor = r.list_cursor
    end = page(many, ("page_list", {"direction": "next", "count": None}), cursor, "That was the whole list.")
    assert end.tables == [] and end.answer == "That was the whole list."  # nothing left: no table


def test_next_10_without_show_table_still_gets_a_table_and_drops_the_list_from_the_text(many):
    first = page(many, ("overdue_tasks", {"critical_only": False, "limit": 10}), None)
    rows_text = "\n".join(f"{tid(i)} Overdue task {i}" for i in range(11, 21))
    r = ask(many, ScriptedChatLLM(tool_turn(("page_list", {"direction": "next", "count": 10})),
                                  final_turn(f"Here are the next ones:\n{rows_text}")), cursor=first.list_cursor)
    [t] = r.tables
    assert ids(t) == [tid(i) for i in range(11, 21)]
    assert r.answer == "Here are the next ones." and "OD-0" not in r.answer and "Overdue task" not in r.answer
    assert r.task_ids == [] and r.verification == "passed"


def test_a_list_written_only_as_text_gives_the_code_lead(many):
    listed = "; ".join(f"{tid(i)} (Overdue task {i})" for i in range(1, 11))
    r = ask(many, ScriptedChatLLM(tool_turn(("overdue_tasks", {"critical_only": False})), final_turn(listed)))
    assert r.answer == "Overdue tasks, most late first." and len(r.tables[0]["rows"]) == 10


def test_show_table_max_rows_shortens_the_automatic_table_and_paging_follows(many):
    r = ask(many, ScriptedChatLLM(tool_turn(("overdue_tasks", {"critical_only": False})),
                                  tool_turn(("show_table", {"result_id": "r1", "max_rows": 3})),
                                  final_turn("Top ones.")))
    [t] = r.tables  # no second table
    assert ids(t) == [tid(1), tid(2), tid(3)] and t["footer"] == "Showing 1-3 of 62. Ask for more to see the rest."
    nxt = page(many, ("page_list", {"direction": "next", "count": None}), r.list_cursor)
    assert ids(nxt.tables[0]) == [tid(i) for i in range(4, 7)]


def test_page_list_without_an_earlier_list_is_refused(many):
    llm = ScriptedChatLLM(tool_turn(("page_list", {"direction": "next", "count": 10})),
                          final_turn("Which list would you like?"))
    r = ask(many, llm)
    err = json.loads(llm.tool_results()[0]["content"])["error"]
    assert "no earlier task list" in err and r.tables == [] and r.list_cursor is None


@pytest.mark.parametrize("bad", [{"tool": "find_tasks"}, {"tool": "x", "args": {}, "offset": -1}, "junk"])
def test_an_invalid_cursor_is_ignored(many, bad):
    llm = ScriptedChatLLM(tool_turn(("page_list", {"direction": "next", "count": None})), final_turn("Which list?"))
    r = ask(many, llm, cursor=bad if isinstance(bad, dict) else {"tool": bad})
    assert r.tables == [] and "no earlier task list" in json.loads(llm.tool_results()[0]["content"])["error"]


def test_a_list_cursor_survives_an_unrelated_question(many):
    first = page(many, ("overdue_tasks", {"critical_only": False}), None)
    other = ask(many, ScriptedChatLLM(tool_turn(("my_scope", {})), final_turn("You are the Cutover Manager.")),
                cursor=first.list_cursor)
    assert other.tables == [] and other.list_cursor == first.list_cursor
    nxt = page(many, ("page_list", {"direction": "next", "count": None}), other.list_cursor)
    assert ids(nxt.tables[0])[0] == tid(11)


# --- roles, guard, text answers ---------------------------------------------------------------------------------


@pytest.fixture
def small(tmp_path):
    engine, ro, _, _ = build(tmp_path)
    yield engine, ro
    engine.dispose()
    ro.dispose()


def test_assignee_pages_only_their_own_tasks(small):
    first = ask(small, ScriptedChatLLM(tool_turn(("list_tasks", {"status_group": "all", "phase": None, "stream": None,
                                                                 "limit": 1})), final_turn("Your first task.")),
                role="Assignee", email=T1)
    assert ids(first.tables[0]) == ["A"]
    assert first.tables[0]["footer"] == "Showing 1-1 of 2. Ask for more to see the rest."
    llm = ScriptedChatLLM(tool_turn(("page_list", {"direction": "next", "count": None})), final_turn("Your next task."))
    nxt = ask(small, llm, cursor=first.list_cursor, role="Assignee", email=T1)
    assert ids(nxt.tables[0]) == ["C"] and nxt.tables[0]["footer"] == "Showing 2-2 of 2. That is all 2."


@pytest.mark.parametrize("tool", ["overdue_by", "completion_curve"])  # not list tools; the Assignee lacks both
def test_a_cursor_for_a_tool_the_role_lacks_is_refused(small, tool):
    # fix-chat-schedule-questions: find_tasks is now offered to every role (scoped), so it is no longer an example
    cursor = {"tool": tool, "args": {}, "offset": 0, "limit": 10, "shown": 10, "total": 50}
    llm = ScriptedChatLLM(tool_turn(("page_list", {"direction": "next", "count": None})), final_turn("Which list?"))
    r = ask(small, llm, cursor=cursor, role="Assignee", email=T1)
    assert r.tables == [] and "cannot be paged" in json.loads(llm.tool_results()[0]["content"])["error"]


def test_precision_guard_still_blocks_a_fabricated_number_in_the_lead(many):
    llm = ScriptedChatLLM(tool_turn(("overdue_tasks", {"critical_only": False})),
                          final_turn("There are 99 overdue tasks."), final_turn("There are 99 overdue tasks."))
    r = ask(many, llm)
    assert r.answer == UNVERIFIED and r.tables == [] and r.verification == "failed"
    assert r.list_cursor is None  # a blocked answer does not move the list


def test_text_answers_keep_tasks_referenced(small):
    r = ask(small, ScriptedChatLLM(tool_turn(("get_task", {"task_id": "A"})), final_turn("A is open.", ["A"])))
    assert r.answer == "A is open." and r.task_ids == ["A"] and r.tables == []


# --- pure helpers ---------------------------------------------------------------------------------------------


def test_list_footer_wording():
    assert list_footer(1, 10, 62) == "Showing 1-10 of 62. Ask for more to see the rest."
    assert list_footer(21, 25, 62) == "Showing 21-25 of 62. Ask for more to see the rest."
    assert list_footer(53, 62, 62) == "Showing 53-62 of 62. That is all 62."
    assert list_footer(1, 50, 62, capped=True) == "Showing 1-50 of 62. 12 more remain: ask for more to see them."


def test_drop_task_details_keeps_only_the_lead():
    ids_, names = {"OD-001", "OD-002"}, {"Overdue task 1", "Load data"}
    assert drop_task_details("Two are late: OD-001 and OD-002.", ids_, names) == "Two are late."
    assert drop_task_details("Most late first.\n1. OD-001 Overdue task 1\n2. OD-002", ids_, names) == "Most late first."
    assert drop_task_details("Load data is the worst.", ids_, names) == ""  # a name (with a space) counts too
    assert drop_task_details("Nothing about tasks here.", ids_, names) == "Nothing about tasks here."
    assert drop_task_details("OD-0010 is not OD-001.", {"OD-001"}, set()) == ""  # whole-ID match


def test_owner_column_is_wide_enough_for_the_longest_email():
    widths = column_widths(TABLE_COLUMNS, [["OD-001", "Overdue task 1", OWNER, "Not Started", 239, ""]])
    assert widths["Owner"] >= len(OWNER) * CHAR_PX + PAD_PX
    assert widths["Task ID"] >= len("Task ID") * CHAR_PX  # the header fits too


# --- the Chat page ----------------------------------------------------------------------------------------------


@pytest.fixture
def page_env(many, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield monkeypatch
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_page_next_10_is_a_table_with_the_same_columns_and_a_footer(page_env):
    fake = ScriptedChatLLM(tool_turn(("cutover_brief", {}), ("overdue_tasks", {"critical_only": False, "limit": 10})),
                           final_turn("Here is where the cutover stands."),
                           tool_turn(("page_list", {"direction": "next", "count": 10})),
                           final_turn("Here are the next ones: " + ", ".join(tid(i) for i in range(11, 21))))
    page_env.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = manager(PAGE).run()
    at.chat_input[0].set_value("how is the cutover going").run()
    at.chat_input[0].set_value("show me next 10").run()
    assert not at.exception
    first, second = at.dataframe[0].value, at.dataframe[1].value
    assert list(first.columns) == list(second.columns) == TABLE_COLUMNS
    assert list(second["Task ID"]) == [tid(i) for i in range(11, 21)]
    captions = [c.value for c in at.caption]
    assert "Showing 1-10 of 62. Ask for more to see the rest." in captions
    assert "Showing 11-20 of 62. Ask for more to see the rest." in captions
    shown = " ".join(m.value for m in at.markdown)
    assert "OD\\-011" not in shown and "OD-011" not in shown  # the rows are not in the text
    assert not any("Tasks referenced" in c for c in captions)
