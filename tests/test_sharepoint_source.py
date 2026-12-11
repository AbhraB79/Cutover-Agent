"""v0.26 SharePoint plan source (mock Graph only): URL validation, the mock-SharePoint-versus-local contract,
eTag/cTag polling, failures keep the last good plan, the audit records the file version, Admin writers."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import openpyxl
import pytest
from sqlalchemy.orm import Session

from cutover.adapters.graph_client import GraphHttp, HostGuard, HttpGraphClient, ClientSecretCredential
from cutover.adapters.plan_excel import ExcelPlanSource, make_plan_source
from cutover.adapters.plan_fetch import SharePointFetcher
from cutover.engine import client_settings as cs
from cutover.engine import plan_location as pl
from cutover.engine.admin_access import AdminActor
from cutover.engine.cm_access import CutoverManagerAccessError, CutoverManagerActor
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import POLL_KEY, check_plan_file, check_plan_source
from graph_fakes import CLIENT, HOST, SECRET, TENANT, TOKEN_PREFIX, FakeSharePoint, FILE_URL
from plan_contract import (
    CLOCK_AT,
    GOLDEN,
    IMPORT_SCENARIOS,
    PLAN_NAME,
    _fresh,
    contract_settings,
    sample_plan,
    snapshot,
)
from plan_helpers import FixedClock, write_plan
from sharepoint_helpers import make_sp_env, sample_bytes
from test_graph_client import assert_no_secret_in_db

pytestmark = pytest.mark.usefixtures("no_network")
GOLDEN_DATA = json.loads(GOLDEN.read_text(encoding="utf-8"))
AUDIT_KEYS = {"etag", "ctag", "last_modified", "modified_by"}
CLOCK = FixedClock(CLOCK_AT)


def sp_fetcher(fake: FakeSharePoint) -> SharePointFetcher:
    http = GraphHttp(fake, HostGuard(download_host=HOST), sleep=lambda s: None)
    return SharePointFetcher(HttpGraphClient(http, ClientSecretCredential(http, TENANT, CLIENT, SECRET)), FILE_URL)


# --- URL validation ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "", "http://contoso.sharepoint.com/sites/a/b/c.xlsx", "https://evil.com/sites/a/b/c.xlsx",
    "https://contoso.sharepoint.com.evil.com/sites/a/b/c.xlsx", "https://user:pw@contoso.sharepoint.com/sites/a/b/c.xlsx",
    "https://contoso.sharepoint.com:8443/sites/a/b/c.xlsx", "https://contoso.sharepoint.com/sites/a/b/c.xlsm",
    "https://contoso.sharepoint.com/sites/a/../b/c.xlsx", "https://contoso.sharepoint.com/sites/a/b%2F..%2Fx/c.xlsx",
    "https://contoso.sharepoint.com/sites/a/b/c.xlsx?web=1", "https://contoso.sharepoint.com/sites/a/b/c.xlsx#x",
    "https://contoso.sharepoint.com/:x:/s/a/EaBcD", "https://contoso.sharepoint.com/c.xlsx",
    "https://contoso.sharepoint.com/sites/a/b/" + "x" * 400 + ".xlsx", "https://contoso.sharepoint.com/sites/a\x00/b/c.xlsx",
    "https://-bad.sharepoint.com/sites/a/b/c.xlsx", "https://contoso.sharepoint.com\\@evil.com/sites/a/b/c.xlsx",
])
def test_sharepoint_url_refused(bad):
    with pytest.raises(cs.SettingError):
        cs.validate_sharepoint_url(bad)


def test_sharepoint_url_accepted():
    assert cs.validate_sharepoint_url(" " + FILE_URL + " ") == FILE_URL
    assert cs.validate_sharepoint_url("https://contoso.sharepoint.com/teams/T/Docs/x.XLSX")


def test_poll_seconds_validation():
    assert cs.validate_poll_seconds("60") == "60" and cs.validate_poll_seconds(30) == "30"
    for bad in ("29", "3601", "x", "1.5"):
        with pytest.raises(cs.SettingError):
            cs.validate_poll_seconds(bad)


# --- contract: mock SharePoint gives exactly the local result -----------------------------------------------


def sharepoint_importer(engine, settings, clock, path, actor):  # noqa: ANN001, ANN201
    fetched = sp_fetcher(FakeSharePoint(path.read_bytes())).fetch()
    with fetched.local_path() as local:
        assert local != path and local.name == PLAN_NAME
        run_import(engine, make_plan_source(settings, local), settings, clock, actor=actor)


@pytest.mark.parametrize("name", sorted(IMPORT_SCENARIOS))
def test_mock_sharepoint_import_equals_the_local_golden(tmp_path, name):
    assert IMPORT_SCENARIOS[name](tmp_path, sharepoint_importer) == GOLDEN_DATA[name]


def _strip(events: list[dict]) -> list[dict]:
    out = []
    for e in events:
        e = dict(e)
        if isinstance(e.get("after_json"), dict):
            e["after_json"] = {k: v for k, v in e["after_json"].items() if k not in AUDIT_KEYS}
        out.append(e)
    return out


def test_mock_sharepoint_watcher_equals_local_and_records_the_file_version(tmp_path):
    engine = _fresh(tmp_path, "w")
    path = sample_plan(tmp_path / "p")
    fake = FakeSharePoint(path.read_bytes(), modified_by_user="Pat Planner")
    f = sp_fetcher(fake)
    assert check_plan_file(engine, contract_settings(), CLOCK, fetcher=f) == "imported"
    assert check_plan_file(engine, contract_settings(), CLOCK, fetcher=f) is None
    got, want = snapshot(engine), GOLDEN_DATA["watch"]
    for k in ("tasks", "task_deps", "people", "support_teams", "plan_imports"):
        assert got[k] == want[k], k
    assert _strip(got["events"]) == want["events"]
    reloaded = [e for e in got["events"] if e["event_type"] == "plan_reloaded"]
    assert reloaded[0]["after_json"]["etag"] == fake.etag() and reloaded[0]["after_json"]["ctag"] == fake.ctag()
    assert reloaded[0]["after_json"]["modified_by"] == "Pat Planner"
    assert reloaded[0]["after_json"]["last_modified"] == "2026-12-01T08:00:00"
    seen = json.loads(got["app_state"]["plan_file_seen"])
    assert seen["version"] == fake.ctag() and seen["source"] == FILE_URL
    assert seen["sha256"] == json.loads(want["app_state"]["plan_file_seen"])["sha256"]


def test_unchanged_ctag_is_not_downloaded_and_same_bytes_new_tag_downloads_once(tmp_path):
    engine = _fresh(tmp_path, "c")
    fake = FakeSharePoint(sample_bytes())
    f = sp_fetcher(fake)
    check_plan_file(engine, contract_settings(), CLOCK, fetcher=f)
    downloads = lambda: sum(1 for s in fake.log if s.url.startswith(f"https://{HOST}/"))  # noqa: E731
    for _ in range(3):
        assert check_plan_file(engine, contract_settings(), CLOCK, fetcher=f) is None
    assert downloads() == 1
    fake.writes += 1  # same bytes, new eTag but same cTag: still no download
    assert check_plan_file(engine, contract_settings(), CLOCK, fetcher=f) is None and downloads() == 1


# --- the configured source end to end --------------------------------------------------------------------------


def test_configured_sharepoint_source_is_polled_and_imported(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    st = env.settings
    assert pl.is_sharepoint(st) and Path(st.plan_path).name == pl.SHAREPOINT_NAME
    assert check_plan_source(env.engine, st, CLOCK, now_real=1000.0) == "imported"
    assert len(env.tasks()) == 65
    assert check_plan_source(env.engine, st, CLOCK, now_real=1030.0) is None  # not due (poll 60 s)
    calls = len(env.fake.graph_calls())
    assert check_plan_source(env.engine, st, CLOCK, now_real=1061.0) is None  # due, unchanged: metadata only
    assert len(env.fake.graph_calls()) == calls + 1
    with Session(env.engine) as s:
        status = pl.source_status(s, st)
    assert status.source_type == "sharepoint" and status.ok and status.tasks == 65 and status.etag
    line = pl.status_line(status, lambda d: "T")
    assert line.startswith("Plan source: SharePoint · cutover_plan.xlsx · last read T · eTag") and "65 tasks" in line


def test_local_readers_fail_closed_under_sharepoint(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    st = env.settings
    assert pl.refuse_if_sharepoint(st) == pl.SHAREPOINT_REFUSAL
    with pytest.raises(FileNotFoundError):
        ExcelPlanSource(st.plan_path).load_tasks()
    from cutover.agent import main

    assert main._tick_plan_source(ExcelPlanSource(env.base.plan_path), env.base.plan_path, st) is None


@pytest.mark.parametrize("break_it,words", [
    (lambda f: setattr(f, "token_status", 401), "sign-in to Microsoft failed"),
    (lambda f: f.fail_next.extend([("status", 403)]), "no access to the site"),
    (lambda f: f.fail_next.extend([("status", 404)]), "file not found at the SharePoint location"),
    (lambda f: f.fail_next.extend([("status", 429, {"Retry-After": "1"})] * 3), "throttled"),
    (lambda f: f.fail_next.extend([("timeout",)] * 3), "timeout"),
])
def test_graph_failures_keep_the_last_good_plan(tmp_path, monkeypatch, break_it, words, caplog):
    env = make_sp_env(tmp_path, monkeypatch)
    st = env.settings
    check_plan_source(env.engine, st, CLOCK, now_real=1000.0)
    before = {k: snapshot(env.engine)[k] for k in ("tasks", "task_deps", "people")}
    env.fake.edit_by_user(_edited(sample_bytes()))
    from cutover.engine import ms_connection as mc

    mc._CLIENTS.clear()
    env.fake.tokens_issued = 0
    break_it(env.fake)
    if words == "sign-in to Microsoft failed":  # force a new token request
        monkeypatch.setattr(mc, "TRANSPORT_FACTORY", lambda: env.fake)
    with caplog.at_level(logging.DEBUG):
        assert check_plan_source(env.engine, st, CLOCK, now_real=2000.0) in (None, "failed")
    assert {k: snapshot(env.engine)[k] for k in ("tasks", "task_deps", "people")} == before
    with Session(env.engine) as s:
        lr = pl.last_read(s)
    assert not lr["ok"] and words in lr["error"]
    assert SECRET not in caplog.text and TOKEN_PREFIX not in caplog.text
    assert_no_secret_in_db(env.engine)


def _edited(data: bytes) -> bytes:
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.worksheets[0]
    ws.cell(row=2, column=3).value = "Renamed in SharePoint"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_corrupt_wrong_headers_and_too_large_keep_the_plan(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    st = env.settings
    check_plan_source(env.engine, st, CLOCK, now_real=1000.0)
    good = {k: snapshot(env.engine)[k] for k in ("tasks", "task_deps", "people")}
    env.fake.edit_by_user(b"PK\x03\x04 not really a workbook")
    assert check_plan_source(env.engine, st, CLOCK, now_real=2000.0) == "failed"
    bad = write_plan(tmp_path / "bad.xlsx", [{"Task ID": "A"}], headers=["Task ID", "Task Name"])
    env.fake.edit_by_user(bad.read_bytes())
    assert check_plan_source(env.engine, st, CLOCK, now_real=3000.0) == "failed"
    with Session(env.engine) as s:
        assert "Required column(s) missing" in pl.last_read(s)["error"]
    from cutover.adapters import plan_excel

    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 100)
    env.fake.edit_by_user(sample_bytes())
    downloads = lambda: sum(1 for x in env.fake.log if x.url.startswith(f"https://{HOST}/"))  # noqa: E731
    n = downloads()
    assert check_plan_source(env.engine, st, CLOCK, now_real=4000.0) is None  # refused before downloading
    with Session(env.engine) as s:
        assert "too large" in pl.last_read(s)["error"]
    assert downloads() == n
    assert {k: snapshot(env.engine)[k] for k in ("tasks", "task_deps", "people")} == good
    assert [e.event_type for e in env.events("plan_reload_failed")] == ["plan_reload_failed"] * 2


def test_settings_or_secret_missing_is_shown_and_nothing_is_called(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    from cutover.engine import ms_connection as mc

    mc.clear_secret(env.engine, env.admin, env.base)
    assert check_plan_source(env.engine, env.settings, CLOCK, now_real=1000.0) is None
    with Session(env.engine) as s:
        assert "client secret not set" in pl.last_read(s)["error"]
    assert env.fake.log == []
    with Session(env.engine) as s, s.begin():
        cs.clear_plan_value(s, env.cm, env.base, cs.PLAN_SHAREPOINT_URL)
    with Session(env.engine) as s:
        f = pl.make_plan_fetcher(env.settings, s)
    assert isinstance(f, pl.Unavailable) and "location not set" in f.reason


def test_mock_mode_is_labelled_and_refused_outside_test_mode(tmp_path, monkeypatch):
    import shutil

    from plan_helpers import SAMPLE_PLAN

    env = make_sp_env(tmp_path, monkeypatch, ms_graph_mode="mock", ms_mock_dir=str(tmp_path / "mock"))
    (tmp_path / "mock").mkdir()
    shutil.copyfile(SAMPLE_PLAN, tmp_path / "mock" / "cutover_plan.xlsx")
    assert check_plan_source(env.engine, env.settings, CLOCK, now_real=1000.0) == "imported"
    with Session(env.engine) as s:
        status = pl.source_status(s, env.settings)
    assert status.source_label == "SharePoint (MOCK)" and "SharePoint (MOCK)" in pl.status_line(status, str)
    real_mail = env.base.model_copy(update={"mail_provider": "imap_smtp"})
    with Session(env.engine) as s:
        f = pl.make_plan_fetcher(real_mail.model_copy(update={"plan_path": env.settings.plan_path}), s)
    assert isinstance(f, pl.Unavailable) and "test-mode only" in f.reason


# --- Cutover Manager writers (v0.27; Admin before) -------------------------------------------------------------------------------------


def test_switching_source_needs_the_word_while_tasks_exist_and_probe_writes_nothing(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    check_plan_source(env.engine, env.settings, CLOCK, now_real=1000.0)
    other = FILE_URL.replace("cutover_plan", "other")
    with Session(env.engine) as s, s.begin():
        for call in (lambda: pl.set_source(s, env.cm, env.base, "local"),
                     lambda: pl.set_source(s, env.cm, env.base, "sharepoint", url=other)):
            with pytest.raises(cs.SettingError, match="CHANGE PLAN"):
                call()
        pl.set_source(s, env.cm, env.base, "sharepoint", url=FILE_URL)  # no change: no word needed
    before = snapshot(env.engine)
    with Session(env.engine) as s:
        r = pl.probe_sharepoint(s, env.cm, env.base, FILE_URL)
        bad = pl.probe_sharepoint(s, env.cm, env.base, "https://evil.com/x.xlsx")
    assert r.ok and r.tasks == 65 and r.would_add == 0 and r.would_remove == 0
    assert not bad.ok and "sharepoint.com" in bad.error
    assert snapshot(env.engine) == before
    with Session(env.engine) as s, s.begin():
        pl.set_source(s, env.cm, env.base, "local", confirm=pl.CONFIRM_WORD)
    assert not pl.is_sharepoint(env.settings)


def test_cutover_manager_only(tmp_path, monkeypatch):
    """v0.27 (was test_admin_only): refused for a forged actor AND for the verified Admin (separation of duties)."""
    env = make_sp_env(tmp_path, monkeypatch)
    for bad in (AdminActor(token=""), env.admin, CutoverManagerActor(token="")):
        with Session(env.engine) as s:
            for call in (lambda: pl.set_source(s, bad, env.base, "local"),
                         lambda: pl.set_poll_seconds(s, bad, env.base, "60"),
                         lambda: pl.probe_sharepoint(s, bad, env.base, FILE_URL)):
                with pytest.raises(CutoverManagerAccessError):
                    call()
    with Session(env.engine) as s, s.begin():
        assert pl.set_poll_seconds(s, env.cm, env.base, "120") == "120"
    with Session(env.engine) as s:
        assert pl.poll_seconds(s, env.base) == 120


def test_poll_state_is_real_time(tmp_path, monkeypatch):
    env = make_sp_env(tmp_path, monkeypatch)
    check_plan_source(env.engine, env.settings, CLOCK, now_real=1000.0)
    from cutover.db import get_state

    with Session(env.engine) as s:
        assert float(get_state(s, POLL_KEY)) == 1000.0
