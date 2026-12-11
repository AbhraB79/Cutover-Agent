"""v0.26 Graph client and Microsoft connection: host allow-list, retries, tokens, secrets never leak, mock gate.
No test touches the network (no_network fixture + scripted transports only)."""

from __future__ import annotations

import logging
import shutil
from datetime import date

import pytest
from pydantic import SecretStr
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from cutover.adapters import graph_client as gc
from cutover.adapters.graph_client import (
    GraphError,
    GraphHttp,
    HostGuard,
    HttpResponse,
    RequestsTransport,
    Transport,
)
from cutover.adapters.graph_mock import MOCK_USER_NAME, FolderGraphClient, mock_refusal
from cutover.adapters.secret_store import MS_CLIENT_SECRET
from cutover.config import Settings
from cutover.db import init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine import ms_connection as mc
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token
from cutover.redact import redact
from graph_fakes import CLIENT, FILE_URL, HOST, SECRET, TENANT, TOKEN_PREFIX, FakeSharePoint, sample_bytes

pytestmark = pytest.mark.usefixtures("no_network")
PW = "admin-pw"


class Boom(Transport):
    def send(self, *a, **k):  # noqa: ANN002, ANN003, ANN201
        raise AssertionError("the transport must not be reached")


def http(fake: Transport, host: str | None = HOST, sleeps: list | None = None) -> GraphHttp:
    return GraphHttp(fake, HostGuard(download_host=host), sleep=(sleeps.append if sleeps is not None else lambda s: None))


def client(fake: FakeSharePoint, sleeps: list | None = None) -> gc.HttpGraphClient:
    h = http(fake, sleeps=sleeps)
    return gc.HttpGraphClient(h, gc.ClientSecretCredential(h, TENANT, CLIENT, SECRET))


# --- host allow-list ----------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://evil.com/x", "https://graph.microsoft.com.evil.com/v1.0/x", "http://graph.microsoft.com/v1.0/x",
    "https://user:pw@graph.microsoft.com/v1.0/x", "https://graph.microsoft.com:8443/v1.0/x",
    "https://login.microsoftonline.us/x", "https://graph.microsoft.us/v1.0/x", "ftp://graph.microsoft.com/x",
    f"https://{HOST}/sites/x", "https://other.sharepoint.com/x", "not a url", "https://[::1/x",
])
def test_host_guard_refuses_everything_else_before_sending(url):
    with pytest.raises(GraphError) as e:
        http(Boom()).request("GET", url)
    assert e.value.kind == "host_refused"


def test_real_requests_transport_is_never_reached_for_a_foreign_host():
    h = GraphHttp(RequestsTransport(), HostGuard(download_host=HOST))
    for url in ("https://example.org/", "https://evil.sharepoint.com/x", "http://graph.microsoft.com/"):
        with pytest.raises(GraphError, match="not an allowed Microsoft host"):
            h.request("GET", url)
        with pytest.raises(GraphError):
            h.request("GET", url, download=True)


def test_download_host_is_exact_and_only_for_downloads():
    guard = HostGuard(download_host=HOST)
    guard.check(f"https://{HOST}/_layouts/download", download=True)
    for url in (f"https://x.{HOST}/a", "https://evil.sharepoint.com/a", f"http://{HOST}/a"):
        with pytest.raises(GraphError):
            guard.check(url, download=True)
    with pytest.raises(GraphError):
        guard.check(f"https://{HOST}/a")  # not for normal (authenticated) calls
    with pytest.raises(GraphError):
        HostGuard().check(f"https://{HOST}/a", download=True)  # no plan URL configured: no download host
    guard.check("https://graph.microsoft.com/v1.0/x")
    guard.check("https://login.microsoftonline.com/t/oauth2/v2.0/token")


def test_redirect_to_another_host_is_refused_and_no_token_leaves():
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    ref = c.resolve(FILE_URL)
    orig = fake._graph

    def evil(method, path, headers, body):  # noqa: ANN001, ANN202
        if path.endswith("/content"):
            return HttpResponse(302, {"location": "https://evil.example/steal"}, b"")
        return orig(method, path, headers, body)

    fake._graph = evil
    with pytest.raises(GraphError, match="not an allowed"):
        c.download(ref, 10_000_000)
    assert all("evil" not in s.url for s in fake.log)


# --- calls, tokens, retries ----------------------------------------------------------------------------


def test_resolve_metadata_download_and_token_cache():
    fake = FakeSharePoint(sample_bytes(), modified_by_user="Pat Planner")
    c = client(fake)
    ref = c.resolve(FILE_URL)
    meta = c.metadata(ref)
    assert (ref.drive_id, ref.item_id) == ("b!drive-1", "01ITEM")
    assert meta.etag == fake.etag() and meta.ctag == fake.ctag() and meta.size == len(fake.content)
    assert meta.modified_by == "Pat Planner" and meta.modified_by_app_id is None
    assert meta.last_modified.isoformat() == "2026-12-01T08:00:00"
    assert c.download(ref, 10_000_000) == fake.content
    assert fake.tokens_issued == 1  # cached
    dl = [s for s in fake.log if s.url.startswith(f"https://{HOST}/")]
    assert len(dl) == 1 and not any(k.lower() == "authorization" for k in dl[0].headers)


def test_download_cap():
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    with pytest.raises(GraphError) as e:
        c.download(c.resolve(FILE_URL), 100)
    assert e.value.kind == "too_large"


def test_401_drops_the_cached_token():
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    ref = c.resolve(FILE_URL)
    fake.fail_next.append(("status", 401))
    with pytest.raises(GraphError) as e:
        c.metadata(ref)
    assert e.value.kind == "unauthorized"
    c.metadata(ref)
    assert fake.tokens_issued == 2


def test_retry_after_is_honoured_then_success():
    fake = FakeSharePoint(sample_bytes())
    sleeps: list = []
    c = client(fake, sleeps)
    ref = c.resolve(FILE_URL)
    fake.fail_next += [("status", 429, {"Retry-After": "2"}), ("status", 503)]
    assert c.metadata(ref).etag == fake.etag()
    assert sleeps == [2.0, 2.0]  # Retry-After, then exponential backoff (2nd attempt -> 2 s)


@pytest.mark.parametrize("fails,kind", [([("status", 503)] * 3, "throttled"), ([("timeout",)] * 3, "timeout"),
                                        ([("network",)] * 3, "network")])
def test_retries_give_up_with_safe_words(fails, kind):
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    ref = c.resolve(FILE_URL)
    fake.fail_next += fails
    with pytest.raises(GraphError) as e:
        c.metadata(ref)
    assert e.value.kind == kind


def test_total_wait_is_capped():
    fake = FakeSharePoint(sample_bytes())
    sleeps: list = []
    c = client(fake, sleeps)
    ref = c.resolve(FILE_URL)
    fake.fail_next += [("status", 429, {"Retry-After": "3600"})]
    with pytest.raises(GraphError, match="throttled"):
        c.metadata(ref)
    assert sleeps == []  # never waits past MAX_TOTAL_WAIT


@pytest.mark.parametrize("status,kind", [(403, "forbidden"), (404, "not_found"), (500, "bad_response")])
def test_status_mapping(status, kind):
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    ref = c.resolve(FILE_URL)
    fake.fail_next.append(("status", status))
    with pytest.raises(GraphError) as e:
        c.metadata(ref)
    assert e.value.kind == kind


def test_bad_secret_gives_a_code_never_the_secret_or_body(caplog):
    fake = FakeSharePoint(sample_bytes())
    h = http(fake)
    cred = gc.ClientSecretCredential(h, TENANT, CLIENT, "wrong-secret-value-123")
    with caplog.at_level(logging.DEBUG), pytest.raises(GraphError) as e:
        cred.token()
    assert e.value.kind == "auth" and "invalid_client" in str(e.value)
    assert SECRET not in str(e.value) and "echo" not in str(e.value) and "wrong-secret" not in str(e.value)
    assert "wrong-secret" not in caplog.text and "***" in repr(cred)


def test_tokens_and_secret_are_redacted_everywhere():
    fake = FakeSharePoint(sample_bytes())
    c = client(fake)
    c.metadata(c.resolve(FILE_URL))
    token = f"{TOKEN_PREFIX}1"
    assert redact(f"x {SECRET} y {token}") == "x **** y ****"


# --- Microsoft connection (settings, secret, factory, status) --------------------------------------------


@pytest.fixture
def env(tmp_path):
    from cryptography.fernet import Fernet

    engine = make_engine(f"sqlite:///{tmp_path / 'g.db'}")
    init_db(engine)
    settings = Settings(admin_password=SecretStr(PW), secrets_encryption_key=SecretStr(Fernet.generate_key().decode()),
                        ms_mock_dir=str(tmp_path / "mock"))
    yield engine, settings, AdminActor(token=admin_token(PW))
    engine.dispose()


def configure(engine, settings, admin) -> None:  # noqa: ANN001
    with Session(engine) as s, s.begin():
        mc.set_setting(s, admin, settings, cs.MS_TENANT_ID, TENANT.upper())
        mc.set_setting(s, admin, settings, cs.MS_CLIENT_ID, CLIENT)
    mc.set_secret(engine, admin, settings, SECRET)


@pytest.mark.parametrize("bad", ["", "x", "not-a-guid", "1111-2222", "contoso", "-bad.com", "a b.com", "c\x00.com"])
def test_tenant_validation_refuses(bad):
    with pytest.raises(cs.SettingError):
        cs.validate_tenant_id(bad)


def test_tenant_and_client_validation_accepts():
    assert cs.validate_tenant_id(TENANT.upper()) == TENANT
    assert cs.validate_tenant_id("Contoso.onmicrosoft.com") == "contoso.onmicrosoft.com"
    assert cs.validate_client_id(CLIENT) == CLIENT
    for bad in ("contoso.com", "", "1234"):
        with pytest.raises(cs.SettingError):
            cs.validate_client_id(bad)
    assert cs.validate_date("2027-03-01") == "2027-03-01"
    for bad in ("2027-13-01", "1.3.2027", ""):
        with pytest.raises(cs.SettingError):
            cs.validate_date(bad)


def test_factory_needs_every_piece(env):
    engine, settings, admin = env
    with pytest.raises(GraphError, match="tenant ID missing"):
        mc.make_graph_client(engine, settings)
    with Session(engine) as s, s.begin():
        mc.set_setting(s, admin, settings, cs.MS_TENANT_ID, TENANT)
    with pytest.raises(GraphError, match="client ID missing"):
        mc.make_graph_client(engine, settings)
    with Session(engine) as s, s.begin():
        mc.set_setting(s, admin, settings, cs.MS_CLIENT_ID, CLIENT)
    with pytest.raises(GraphError, match="client secret not set"):
        mc.make_graph_client(engine, settings)
    locked = settings.model_copy(update={"secrets_encryption_key": SecretStr("")})
    with pytest.raises(GraphError, match="secret store locked"):
        mc.make_graph_client(engine, locked)


def test_check_connection_ok_and_failure_are_safe(env, monkeypatch, caplog):
    engine, settings, admin = env
    configure(engine, settings, admin)
    fake = FakeSharePoint(sample_bytes())
    monkeypatch.setattr(mc, "TRANSPORT_FACTORY", lambda: fake)
    with caplog.at_level(logging.DEBUG):
        ok, words = mc.check_connection(engine, admin, settings, FILE_URL)
        assert ok and words == "sign-in ok, site reachable"
        fake.token_status = 400
        mc._CLIENTS.clear()
        bad = mc.make_graph_client(engine, settings, file_url=FILE_URL)  # fresh credential, no cached token
        monkeypatch.setattr(mc, "make_graph_client", lambda *a, **k: bad)
        ok, words = mc.check_connection(engine, admin, settings, FILE_URL)
    assert not ok and "sign-in to Microsoft failed" in words
    for text_ in (words, caplog.text):
        assert SECRET not in text_ and TOKEN_PREFIX not in text_
    assert_no_secret_in_db(engine)


def test_secret_writers_and_settings_are_admin_only_and_audited_without_values(env):
    engine, settings, admin = env
    for bad in (AdminActor(token=""), AdminActor(token=admin_token("x"))):
        with pytest.raises(AdminAccessError):
            mc.set_secret(engine, bad, settings, SECRET)
        with pytest.raises(AdminAccessError):
            mc.check_connection(engine, bad, settings)
        with Session(engine) as s, pytest.raises(AdminAccessError):
            mc.set_setting(s, bad, settings, cs.MS_TENANT_ID, TENANT)
    configure(engine, settings, admin)
    assert mc.clear_secret(engine, admin, settings) is True
    with Session(engine) as s, pytest.raises(cs.SettingError):
        mc.set_setting(s, admin, settings, "branding.name", "x")  # only the ms.* keys here
    assert_no_secret_in_db(engine)


def test_status_and_expiry_warnings(env):
    engine, settings, admin = env
    st = mc.ms_status(engine, settings, date(2026, 12, 10))
    assert not st.complete and not st.secret_set and st.expires is None and not st.mock
    configure(engine, settings, admin)
    with Session(engine) as s, s.begin():
        mc.set_setting(s, admin, settings, cs.MS_SECRET_EXPIRES, "2027-01-05")
    st = mc.ms_status(engine, settings, date(2026, 12, 10))
    assert st.complete and st.secret_set and st.tenant_id == TENANT and "expires in 26 day(s)" in st.expiry_warning
    assert mc.expiry_warning(date(2027, 1, 5), date(2026, 11, 1)) is None
    assert "EXPIRED" in mc.expiry_warning(date(2027, 1, 5), date(2027, 1, 6))


def assert_no_secret_in_db(engine) -> None:  # noqa: ANN001
    """Scan every text column of every table for the secret and any fake token."""
    with engine.connect() as conn:
        for table in inspect(engine).get_table_names():
            for row in conn.execute(text(f'SELECT * FROM "{table}"')):
                blob = " ".join(str(v) for v in row)
                assert SECRET not in blob, table
                assert TOKEN_PREFIX not in blob, table


# --- mock mode -------------------------------------------------------------------------------------------


def test_mock_is_refused_outside_test_mode(env):
    engine, settings, _ = env
    mock = settings.model_copy(update={"ms_graph_mode": "mock"})
    assert mock_refusal(mock) is None and mc.make_graph_client(engine, mock).is_mock
    for upd in ({"mail_provider": "imap_smtp"}, {"chat_provider": "teams"}, {"dry_run": False}):
        bad = mock.model_copy(update=upd)
        assert mock_refusal(bad)
        with pytest.raises(GraphError) as e:
            mc.make_graph_client(engine, bad)
        assert e.value.kind == "mock_refused"


def test_mock_settings_are_protected():
    for f in ("ms_graph_mode", "ms_mock_dir", "plan_writeback_mode"):
        assert f in cs.PROTECTED
    assert Settings().ms_graph_mode == "real" and Settings().plan_writeback_mode == "range"


def test_folder_mock_emulates_etag_own_writes_conflict_and_lock(tmp_path):
    from plan_helpers import SAMPLE_PLAN

    root = tmp_path / "mock"
    root.mkdir()
    shutil.copyfile(SAMPLE_PLAN, root / "cutover_plan.xlsx")
    c = FolderGraphClient(root)
    ref = c.resolve(FILE_URL)
    m1 = c.metadata(ref)
    assert m1.modified_by == MOCK_USER_NAME and c.download(ref, 10**7) == (root / "cutover_plan.xlsx").read_bytes()
    with pytest.raises(GraphError) as e:
        c.update_cells(ref, [gc.CellWrite("Sheet1", "O2", "Completed")], if_match='"stale"')
    assert e.value.kind == "conflict"
    m2 = c.update_cells(ref, [gc.CellWrite("Sheet1", "O2", "=1+1")], if_match=m1.etag)
    assert m2.etag != m1.etag and m2.modified_by_app_id  # own write
    import openpyxl

    cell = openpyxl.load_workbook(root / "cutover_plan.xlsx")["Sheet1"]["O2"]
    assert cell.value == "=1+1" and cell.data_type == "s"  # literal text, never a formula
    (root / "cutover_plan.xlsx.locked").write_text("")
    with pytest.raises(GraphError) as e:
        c.update_cells(ref, [], if_match=m2.etag)
    assert e.value.kind == "locked"
    for bad in ("https://contoso.sharepoint.com/sites/x/a/missing.xlsx", "https://contoso.sharepoint.com/sites/x/a/.."):
        with pytest.raises(GraphError):
            c.resolve(bad)
