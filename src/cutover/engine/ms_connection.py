"""The Microsoft connection (v0.26, Client Configurability 1c; shared with 1e Graph mail).

Non-secret settings live in client_settings (ms.tenant_id, ms.client_id, ms.client_secret_expires); the client
secret lives ONLY in the secret store (ms.client_secret), entered through a write-only field and shown as
set / not set. Every Admin write here calls require_admin() first (tests/test_admin_access.py ADMIN_WRITERS).

make_graph_client() is THE factory for a GraphClient: MS_GRAPH_MODE=mock gives the dev mock (refused outside
test mode), otherwise a real HttpGraphClient once tenant, client and secret are all set. Nothing here is
reachable from the chat (tests/test_ui_admin.py banned imports).
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.graph_client import (
    ClientSecretCredential,
    GraphClient,
    GraphError,
    GraphHttp,
    HostGuard,
    HttpGraphClient,
    Transport,
    _error,
)
from cutover.adapters.secret_store import MS_CLIENT_SECRET, SecretStoreUnavailable, make_secret_store
from cutover.config import Settings
from cutover.engine.admin_access import AdminActor, require_admin
from cutover.engine.client_settings import (
    MS_CLIENT_ID,
    MS_SECRET_EXPIRES,
    MS_TENANT_ID,
    SettingError,
    clear_value,
    get_value,
    set_value,
)
from cutover.redact import safe_error

log = logging.getLogger(__name__)
MS_KEYS = (MS_TENANT_ID, MS_CLIENT_ID, MS_SECRET_EXPIRES)
EXPIRY_WARN_DAYS = 30

# Tests replace this with a scripted transport; production uses requests (never imported in tests' paths).
TRANSPORT_FACTORY: type[Transport] | None = None
_CLIENTS: dict[tuple, GraphClient] = {}


def _transport() -> Transport:
    if TRANSPORT_FACTORY is not None:
        return TRANSPORT_FACTORY()
    from cutover.adapters.graph_client import RequestsTransport

    return RequestsTransport()


# --- Admin writes ---------------------------------------------------------------------------------------


def set_setting(s: Session, admin: AdminActor, settings: Settings, key: str, value: str) -> str:
    """tenant ID / client ID / secret expiry date (caller commits): validated, one audit event."""
    require_admin(admin, settings)
    if key not in MS_KEYS:
        raise SettingError("unknown setting")
    return set_value(s, admin, settings, key, value)


def clear_setting(s: Session, admin: AdminActor, settings: Settings, key: str) -> str | None:
    require_admin(admin, settings)
    if key not in MS_KEYS:
        raise SettingError("unknown setting")
    return clear_value(s, admin, settings, key)


def set_secret(engine: Engine, admin: AdminActor, settings: Settings, value: str) -> None:
    """Store the client secret (encrypted; audit event says only set: true)."""
    require_admin(admin, settings)
    make_secret_store(engine, settings).set(admin, MS_CLIENT_SECRET, value)


def clear_secret(engine: Engine, admin: AdminActor, settings: Settings) -> bool:
    require_admin(admin, settings)
    return make_secret_store(engine, settings).clear(admin, MS_CLIENT_SECRET)


def check_connection(engine: Engine, admin: AdminActor, settings: Settings,
                     file_url: str | None = None) -> tuple[bool, str]:
    """Acquire a token and make one harmless read. Returns (ok, safe words); never the secret or a token."""
    require_admin(admin, settings)
    try:
        client = make_graph_client(engine, settings, file_url=file_url)
        words = client.test(file_url)
        ok = True
    except GraphError as exc:
        ok, words = False, str(exc)
    except Exception as exc:  # noqa: BLE001 - anything else: safe class + redacted text only
        ok, words = False, safe_error(exc)
    log.info("microsoft connection tested", extra={"fields": {"event": "ms_connection_tested", "ok": ok}})
    return ok, words


# --- the factory ------------------------------------------------------------------------------------------


def make_graph_client(engine: Engine, settings: Settings, *, file_url: str | None = None,
                      transport: Transport | None = None) -> GraphClient:
    """The GraphClient for this deployment. GraphError (config / mock_refused) when it cannot be built.

    file_url: the configured SharePoint plan URL; its host (and only it) may serve the download redirect."""
    if settings.ms_graph_mode == "mock":
        from cutover.adapters.graph_mock import FolderGraphClient, mock_refusal

        if mock_refusal(settings):
            raise _error("mock_refused")
        return FolderGraphClient(settings.ms_mock_dir)
    with Session(engine) as s:
        tenant = get_value(s, settings, MS_TENANT_ID)
        client = get_value(s, settings, MS_CLIENT_ID)
    if not tenant:
        raise _error("config", detail="tenant ID missing")
    if not client:
        raise _error("config", detail="client ID missing")
    try:
        secret = make_secret_store(engine, settings).get(MS_CLIENT_SECRET)
    except SecretStoreUnavailable as exc:
        raise _error("config", detail=str(exc)) from None
    if not secret:
        raise _error("config", detail="client secret not set")
    host = None
    if file_url:
        from urllib.parse import urlsplit

        host = (urlsplit(file_url).hostname or "").lower() or None
    if transport is not None:  # an explicit transport (tests): never cached
        http = GraphHttp(transport, HostGuard(download_host=host))
        return HttpGraphClient(http, ClientSecretCredential(http, tenant, client, secret))
    # one client per process and connection, so the access token and the resolved file are reused between
    # polls (in memory only; the key holds a hash of the secret, never the secret)
    key = (tenant, client, hashlib.sha256(secret.encode()).hexdigest(), host, id(TRANSPORT_FACTORY))
    cached = _CLIENTS.get(key)
    if cached is None:
        _CLIENTS.clear()
        http = GraphHttp(_transport(), HostGuard(download_host=host))
        cached = _CLIENTS[key] = HttpGraphClient(http, ClientSecretCredential(http, tenant, client, secret))
    return cached


# --- status (Admin section, Status line) -------------------------------------------------------------


@dataclass(frozen=True)
class MsStatus:
    mock: bool
    mock_refused: str | None
    tenant_id: str | None
    client_id: str | None
    secret_set: bool
    secret_changed_utc: datetime | None
    secret_store_ok: bool
    secret_store_reason: str
    expires: date | None
    expiry_warning: str | None

    @property
    def complete(self) -> bool:
        return self.mock or bool(self.tenant_id and self.client_id and self.secret_set)


def expiry_warning(expires: date | None, today: date) -> str | None:
    if expires is None:
        return None
    days = (expires - today).days
    if days < 0:
        return f"the client secret EXPIRED on {expires.isoformat()}: sign-in will fail; ask client IT for a new one"
    if days <= EXPIRY_WARN_DAYS:
        return f"the client secret expires in {days} day(s) ({expires.isoformat()}): ask client IT for a new one"
    return None


def ms_status(engine: Engine, settings: Settings, today: date) -> MsStatus:
    from cutover.adapters.graph_mock import mock_refusal

    store = make_secret_store(engine, settings)
    ok, why = store.available()
    st = store.status(MS_CLIENT_SECRET)
    with Session(engine) as s:
        tenant = get_value(s, settings, MS_TENANT_ID)
        client = get_value(s, settings, MS_CLIENT_ID)
        exp_raw = get_value(s, settings, MS_SECRET_EXPIRES)
    expires = date.fromisoformat(exp_raw) if exp_raw else None
    mock = settings.ms_graph_mode == "mock"
    return MsStatus(mock, mock_refusal(settings) if mock else None, tenant, client, st.is_set, st.updated_utc, ok,
                    why, expires, expiry_warning(expires, today))
