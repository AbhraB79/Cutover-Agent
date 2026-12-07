"""Chat page (Phase 12 change request): one conversation for every role, charts drawn from tool
results by code, Yes / No only as message shortcuts, unverified answers never shown."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import cutover.adapters.llm as llm_mod
from cutover.config import get_settings
from cutover.engine.chat import UNVERIFIED

from chat_helpers import build
from llm_fakes import ScriptedChatLLM, final_turn, tool_turn
from ui_helpers import as_viewer

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "chat.py")


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield monkeypatch
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def page(role: str = "Leadership", **kw):  # noqa: ANN003, ANN202
    return as_viewer(AppTest.from_file(PAGE, default_timeout=30), role, **kw).run()


def texts(at) -> str:  # noqa: ANN001
    return "\n".join(m.value for m in at.markdown)


def brief_then(*later):  # noqa: ANN001, ANN202
    """First question: the brief with the offer. Then the given turns."""
    def copy_brief(messages):  # noqa: ANN001, ANN202
        brief = json.loads(messages[-1]["content"][0]["content"])["data"]["suggested_brief"]
        return tool_turn(("final_answer", {"answer": brief, "task_ids": [], "offers_choice": True}))
    return ScriptedChatLLM(tool_turn(("cutover_brief", {})), copy_brief, *later)


def test_yes_button_sends_yes_as_an_ordinary_message(ui) -> None:  # noqa: ANN001
    fake = brief_then(tool_turn(("overdue_tasks", {"critical_only": False})),
                      tool_turn(("show_table", {"result_id": "r1", "max_rows": 10})),
                      final_turn("Here are the 5 overdue tasks, worst first."))
    ui.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = page()
    at.chat_input[0].set_value("How are we doing?").run()
    assert not at.exception and "Would you like the list" in texts(at)
    next(b for b in at.button if b.label == "Yes").click().run()
    assert not at.exception
    yes_request = fake.requests[2]["messages"]  # the third model call is the first of the "yes" question
    assert "How are we doing?" in yes_request[0]["content"] and "yes" in yes_request[-1]["content"]
    assert at.dataframe and len(at.dataframe[0].value) == 5
    assert not [b for b in at.button if b.label == "Yes"]  # the offer was answered


def test_chart_follow_up_is_drawn_from_the_tool_result(ui) -> None:  # noqa: ANN001
    fake = brief_then(tool_turn(("overdue_by", {"dimension": "workstream"})),
                      tool_turn(("make_chart", {"result_id": "r1", "chart_type": "bar", "value": "overdue"}),
                                ("make_chart", {"result_id": "r1", "chart_type": "pie", "value": "overdue"})),
                      final_turn("Finance has 3 overdue tasks; Basis and HR have 1 each."))
    ui.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = page()
    at.chat_input[0].set_value("How are we doing?").run()
    at.chat_input[0].set_value("give me a bar chart and pie chart of overdue tasks by workstream").run()
    assert not at.exception
    assert len(at.get("plotly_chart")) == 2
    groups = json.loads(fake.tool_results()[-3]["content"])["data"]["groups"]
    table = at.dataframe[0].value  # the table view under the first chart
    assert table[""].tolist() == [g["group"] for g in groups] and table["overdue"].tolist() == [g["overdue"] for g in
                                                                                               groups]
    assert "Finance has 3 overdue tasks" in texts(at)


def test_unverified_answer_is_never_shown(ui) -> None:  # noqa: ANN001
    fake = ScriptedChatLLM(tool_turn(("cutover_brief", {})), final_turn("42 tasks are overdue."),
                           final_turn("Still 42 tasks are overdue."))
    ui.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = page()
    at.chat_input[0].set_value("how many overdue?").run()
    assert not at.exception and "42" not in texts(at)
    assert "could not verify" in texts(at)
    assert UNVERIFIED.split(",")[0].split(" ")[0] in texts(at)


def test_cutover_manager_page_uses_the_same_loop(ui) -> None:  # noqa: ANN001
    fake = ScriptedChatLLM(tool_turn(("cutover_brief", {}), ("overdue_tasks", {"critical_only": False})),
                           tool_turn(("show_table", {"result_id": "r1", "max_rows": 10})),
                           final_turn("5 tasks are overdue, 2 of them critical."))
    ui.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = page("Cutover Manager", unlocked=True)
    at.chat_input[0].set_value("status?").run()
    assert not at.exception and at.dataframe and not [b for b in at.button if b.label == "Yes"]
    assert "delay_what_if" in {t["name"] for t in fake.requests[0]["tools"]}
