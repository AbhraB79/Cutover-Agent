"""v0.24: today's plan import path still gives exactly the golden v0.23 result.

The golden file was written on the unmodified v0.23 code (tests/plan_contract.py --write). If this
test fails, the import itself changed behaviour, independent of the new plan-source layer.
"""

from __future__ import annotations

import json

import pytest

from plan_contract import GOLDEN, IMPORT_SCENARIOS, old_importer, old_watcher, scenario_watch

GOLDEN_DATA = json.loads(GOLDEN.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(IMPORT_SCENARIOS))
def test_old_import_path_matches_golden(tmp_path, name):
    assert IMPORT_SCENARIOS[name](tmp_path, old_importer) == GOLDEN_DATA[name]


def test_old_watch_path_matches_golden(tmp_path):
    assert scenario_watch(tmp_path, old_watcher) == GOLDEN_DATA["watch"]


def test_golden_covers_the_rules_that_matter():
    """Guard against a vacuous golden file: real tasks, deps, Reviewed values, a failed import."""
    sample, ext = GOLDEN_DATA["sample"], GOLDEN_DATA["extended"]
    assert len(sample["tasks"]) == 65 and sample["task_deps"]
    assert sample["app_state"]["plan_has_reviewed_column"] == "false"
    assert ext["app_state"]["plan_has_reviewed_column"] == "true"
    assert {t["review_status"] for t in ext["tasks"]} == {"Yes", "No"}
    assert any(t["completion_mode"] == "Auto" for t in ext["tasks"]) and ext["people"]
    bad = GOLDEN_DATA["bad_headers"]
    assert [i["ok"] for i in bad["plan_imports"]] == [True, False]
    assert len(bad["tasks"]) == 65 and not any(t["removed"] for t in bad["tasks"])
    re = {e["event_type"] for e in GOLDEN_DATA["reimport"]["events"]}
    assert {"task_created", "task_plan_updated", "task_removed", "plan_imported"} <= re
    watch = GOLDEN_DATA["watch"]
    assert watch["results"] == ["imported", None] and watch["app_state"]["plan_file_seen"]
