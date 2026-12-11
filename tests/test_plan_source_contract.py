"""v0.24 contract: the same plan through the OLD path and through the NEW PlanFetcher interface gives the
same tasks, dependencies, Reviewed values, app_state and audit events (and both equal the golden v0.23
snapshot). A non-local source (FakeRemoteSource, tests only) works through the same importer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

import cutover
from cutover.adapters.plan_excel import make_plan_source
from cutover.adapters.plan_fetch import FETCHERS, SOURCE_LOCAL, LocalFileSource
from cutover.engine.plan_location import make_plan_fetcher
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from plan_contract import (
    GOLDEN,
    IMPORT_SCENARIOS,
    PLAN_NAME,
    CLOCK_AT,
    contract_settings,
    old_importer,
    old_watcher,
    run_all,
    sample_plan,
    scenario_watch,
    _fresh,
    _age,
    snapshot,
)
from plan_fakes import FakeRemoteSource
from plan_helpers import FixedClock

GOLDEN_DATA = json.loads(GOLDEN.read_text(encoding="utf-8"))


def _with_path(settings, path: Path):  # noqa: ANN001, ANN202
    return settings.model_copy(update={"plan_path": str(path)})


def new_importer(engine, settings, clock, path, actor):  # noqa: ANN001, ANN201
    """The new path: the factory picks the fetcher for the plan in force (nothing configured = PLAN_PATH)."""
    settings = _with_path(settings, path)
    with Session(engine) as s:
        fetcher = make_plan_fetcher(settings, s)
    assert isinstance(fetcher, LocalFileSource) and fetcher.path == path
    fetched = fetcher.fetch()
    with fetched.local_path() as local:
        assert local == path  # local: the real file, no copy
        run_import(engine, make_plan_source(settings, local), settings, clock, actor=actor)


def new_watcher(engine, settings, clock, path):  # noqa: ANN001, ANN201
    settings = _with_path(settings, path)
    with Session(engine) as s:
        fetcher = make_plan_fetcher(settings, s)
    return check_plan_file(engine, settings, clock, fetcher=fetcher)


def remote_importer(engine, settings, clock, path, actor):  # noqa: ANN001, ANN201
    """A non-local source: the bytes come from memory, the importer is unchanged."""
    fetched = FakeRemoteSource(path.read_bytes(), label=path.name).fetch()
    with fetched.local_path() as local:
        assert local != path and local.name == path.name
        run_import(engine, make_plan_source(settings, local), settings, clock, actor=actor)


@pytest.mark.parametrize("name", sorted(IMPORT_SCENARIOS))
def test_new_interface_equals_golden(tmp_path, name):
    assert IMPORT_SCENARIOS[name](tmp_path, new_importer) == GOLDEN_DATA[name]


@pytest.mark.parametrize("name", sorted(IMPORT_SCENARIOS))
def test_old_and_new_path_agree_in_process(tmp_path, name):
    fn = IMPORT_SCENARIOS[name]
    assert fn(tmp_path / "old", old_importer) == fn(tmp_path / "new", new_importer)


def test_whole_contract_old_versus_new(tmp_path):
    assert run_all(tmp_path / "old", old_importer, old_watcher) == run_all(tmp_path / "new", new_importer,
                                                                           new_watcher)


def test_new_watcher_equals_golden(tmp_path):
    assert scenario_watch(tmp_path, new_watcher) == GOLDEN_DATA["watch"]


@pytest.mark.parametrize("name", sorted(IMPORT_SCENARIOS))
def test_remote_source_gives_the_same_import(tmp_path, name):
    assert IMPORT_SCENARIOS[name](tmp_path, remote_importer) == GOLDEN_DATA[name]


def test_remote_watcher_same_import_and_etag_skips_the_download(tmp_path):
    engine = _fresh(tmp_path, "remote")
    path = sample_plan(tmp_path / "plan")
    data = {"bytes": path.read_bytes()}
    fake = FakeRemoteSource(lambda: data["bytes"], label=PLAN_NAME)
    clock, settings = FixedClock(CLOCK_AT), contract_settings()
    assert check_plan_file(engine, settings, clock, fetcher=fake) == "imported"
    assert check_plan_file(engine, settings, clock, fetcher=fake) is None
    assert fake.fetch_calls == 1  # unchanged etag: not downloaded again
    got, want = snapshot(engine), GOLDEN_DATA["watch"]
    seen = json.loads(got["app_state"].pop("plan_file_seen"))
    want_seen = json.loads(want["app_state"]["plan_file_seen"])
    assert seen.pop("version") and seen == want_seen  # the same sha256 + result; plus the etag
    assert {k: v for k, v in got.items() if k != "app_state"} == {k: v for k, v in want.items()
                                                                 if k not in ("app_state", "results")}
    data["bytes"] = data["bytes"] + b""  # same bytes, same etag: still nothing
    assert check_plan_file(engine, settings, clock, fetcher=fake) is None and fake.fetch_calls == 1


def test_remote_missing_keeps_the_plan(tmp_path):
    engine = _fresh(tmp_path, "gone")
    path = sample_plan(tmp_path / "plan")
    data = {"bytes": path.read_bytes()}
    fake = FakeRemoteSource(lambda: data["bytes"])
    clock, settings = FixedClock(CLOCK_AT), contract_settings()
    check_plan_file(engine, settings, clock, fetcher=fake)
    before = snapshot(engine)
    data["bytes"] = None
    assert check_plan_file(engine, settings, clock, fetcher=fake) is None
    after = snapshot(engine)
    assert after == before


def test_production_registry_is_local_only_and_has_no_fakes():
    # v0.26 (1c) registers the SharePoint fetcher as approved; test fakes stay unregistered
    assert set(FETCHERS) == {SOURCE_LOCAL, "sharepoint"} and FETCHERS[SOURCE_LOCAL] is LocalFileSource
    src = Path(cutover.__file__).parent
    for py in src.rglob("*.py"):
        assert "FakeRemote" not in py.read_text(encoding="utf-8"), py
        assert "plan_fakes" not in py.read_text(encoding="utf-8"), py


def test_local_watch_path_aged(tmp_path):
    """Sanity: the default fetcher (path given, no fetcher) is the local one, as before v0.24."""
    engine = _fresh(tmp_path, "w")
    path = sample_plan(tmp_path / "p")
    _age(path)
    assert check_plan_file(engine, contract_settings(), FixedClock(CLOCK_AT), path) == "imported"
