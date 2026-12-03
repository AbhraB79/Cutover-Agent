"""Smoke test of the Plan & Validation page with Streamlit's built-in AppTest
(runs the page script headless, no browser)."""

from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from ui_helpers import as_viewer, manager

from cutover.config import get_settings

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "plan.py")
APP = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "app.py")


@pytest.fixture
def ui_env(tmp_path, monkeypatch, sample_copy):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(sample_copy))
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield
    get_settings.cache_clear()
    st.cache_resource.clear()


def _button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def test_plan_page_validate_then_import(ui_env):
    at = manager(PAGE).run()
    assert not at.exception
    assert any("No import yet" in i.value for i in at.info)

    _button(at, "Validate only").click().run()
    assert not at.exception
    assert any(h.value == "Validation result (not saved)" for h in at.subheader)
    assert {m.label: m.value for m in at.metric}["Tasks"] == "65"

    _button(at, "Import plan").click().run()
    assert not at.exception
    assert any("Import saved: 65 tasks" in s.value for s in at.success)
    assert any(h.value == "Latest import" for h in at.subheader)


def test_app_router_runs(ui_env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception


def test_plan_page_is_for_coordinators_and_import_needs_unlock(ui_env):
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Workstream Lead", stream="Basis").run()
    assert not at.exception and any("for the Cutover Manager and Leadership" in i.value for i in at.info)
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Leadership", unlocked=True).run()
    assert not at.exception and "Import plan" not in {b.label for b in at.button}
