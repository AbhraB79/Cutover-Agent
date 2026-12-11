"""Microsoft Graph client (v0.26, Client Configurability 1c; shared with 1e Graph mail).

Layers, each small and replaceable:
- Transport: sends ONE HTTP request (RequestsTransport over `requests`; tests use a scripted fake, never the
  network). Redirects are NOT followed by the transport.
- HostGuard: THE outbound rule. Only https to login.microsoftonline.com and graph.microsoft.com, plus exactly
  the SharePoint host of the configured plan URL and only for the unauthenticated GET that follows Graph's
  download redirect. Checked BEFORE every send, redirects included. Public cloud only (sovereign clouds such
  as GCC High / China use other hosts and are out of scope).
- GraphHttp: timeouts, retry with backoff on 429 / 503 / 504 / network errors honouring Retry-After, with a
  hard cap on the total wait so an agent tick never stalls; maps failures to GraphError with SAFE words.
- TokenProvider: ClientSecretCredential now (OAuth2 client credentials, app-only). A certificate or managed
  identity credential is another TokenProvider later; nothing else changes.
- GraphClient: the few calls the plan source and the write-back need.

Secrets: the client secret and every access token are registered with redact.register_secret the moment
they are held, never logged, never put in an exception text, never returned to a caller other than the
transport header. Response bodies are never copied into errors (they can echo request data).
"""

from __future__ import annotations

import json
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from cutover.redact import register_secret

LOGIN_HOST = "login.microsoftonline.com"
GRAPH_HOST = "graph.microsoft.com"
ALLOWED_HOSTS = frozenset({LOGIN_HOST, GRAPH_HOST})
GRAPH = f"https://{GRAPH_HOST}/v1.0"
SCOPE = f"https://{GRAPH_HOST}/.default"
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 30.0
MAX_ATTEMPTS = 3
MAX_TOTAL_WAIT = 20.0  # seconds of backoff per call, at most; after that the next poll tries again
RETRY_STATUS = frozenset({429, 503, 504})
TOKEN_SKEW = 120  # renew this many seconds before the token expires
MAX_JSON_BYTES = 1024 * 1024


# --- errors --------------------------------------------------------------------------------------------


class GraphError(Exception):
    """A Graph failure in SAFE words (no secret, no token, no response body). kind is machine-readable."""

    def __init__(self, kind: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.kind, self.status = kind, status


# kind -> words shown in the Admin tab, the Status line and audit reasons
SAFE_WORDS: dict[str, str] = {
    "config": "Microsoft connection incomplete",
    "host_refused": "refused: not an allowed Microsoft host",
    "auth": "sign-in to Microsoft failed",
    "unauthorized": "access token rejected (401)",
    "forbidden": "no access to the site or file (403): is the Sites.Selected grant in place?",
    "not_found": "file not found at the SharePoint location (404)",
    "throttled": "throttled by Microsoft (429/503); retried next poll",
    "timeout": "Microsoft not reachable (timeout)",
    "network": "Microsoft not reachable (network error)",
    "conflict": "the file changed since it was read (412)",
    "locked": "the file is locked by an editor (423)",
    "too_large": "plan file too large",
    "bad_response": "unexpected answer from Microsoft",
    "mock_refused": "mock Graph is test-mode only (needs MAIL_PROVIDER=mock, CHAT_PROVIDER=mock, DRY_RUN=true)",
}


def _error(kind: str, status: int | None = None, detail: str = "") -> GraphError:
    words = SAFE_WORDS.get(kind, kind)
    return GraphError(kind, f"{words}{f' ({detail})' if detail else ''}", status)


def _status_kind(status: int) -> str:
    return {401: "unauthorized", 403: "forbidden", 404: "not_found", 412: "conflict", 423: "locked",
            429: "throttled", 503: "throttled", 504: "throttled"}.get(status, "bad_response")


# --- transport -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes = b""

    def json(self) -> dict:
        try:
            data = json.loads(self.body.decode("utf-8")) if self.body else {}
        except (UnicodeDecodeError, ValueError):
            raise _error("bad_response", self.status) from None
        if not isinstance(data, dict):
            raise _error("bad_response", self.status)
        return data


class TransportTimeout(Exception):
    pass


class TransportNetworkError(Exception):
    pass


class Transport(ABC):
    @abstractmethod
    def send(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, *,
             timeout: tuple[float, float], max_bytes: int) -> HttpResponse:
        """One request, no redirect following. Raise TransportTimeout / TransportNetworkError; never read more
        than max_bytes of the body (raise GraphError too_large beyond)."""


class RequestsTransport(Transport):
    """The real one (requests). Only ever reached through GraphHttp, i.e. after HostGuard."""

    def __init__(self) -> None:
        import requests  # local: imported only when a real connection is used

        self._requests = requests
        self._session = requests.Session()
        self._session.trust_env = False  # no proxy / netrc credentials from the environment

    def send(self, method, url, headers, body, *, timeout, max_bytes):  # noqa: ANN001, ANN201
        rq = self._requests
        try:
            r = self._session.request(method, url, headers=dict(headers), data=body, timeout=timeout,
                                      allow_redirects=False, stream=True)
        except rq.Timeout:
            raise TransportTimeout() from None
        except rq.RequestException:
            raise TransportNetworkError() from None
        try:
            chunks, size = [], 0
            for chunk in r.iter_content(64 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise _error("too_large", r.status_code)
                chunks.append(chunk)
            return HttpResponse(r.status_code, {k.lower(): v for k, v in r.headers.items()}, b"".join(chunks))
        except rq.Timeout:
            raise TransportTimeout() from None
        except rq.RequestException:
            raise TransportNetworkError() from None
        finally:
            r.close()


# --- host guard ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostGuard:
    """download_host: exactly the SharePoint host of the configured plan URL (or None)."""

    download_host: str | None = None

    def check(self, url: str, *, download: bool = False) -> None:
        try:
            parts = urllib.parse.urlsplit(url)
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            raise _error("host_refused") from None
        if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443):
            raise _error("host_refused")
        if host in ALLOWED_HOSTS and not download:
            return
        if download and self.download_host and host == self.download_host.lower():
            return
        raise _error("host_refused")


# --- HTTP with retries ---------------------------------------------------------------------------------


class GraphHttp:
    def __init__(self, transport: Transport, guard: HostGuard, *, sleep: Callable[[float], None] = time.sleep,
                 max_total_wait: float = MAX_TOTAL_WAIT) -> None:
        self.transport, self.guard, self._sleep, self._max_wait = transport, guard, sleep, max_total_wait

    def request(self, method: str, url: str, *, headers: Mapping[str, str] | None = None, body: bytes | None = None,
                max_bytes: int = MAX_JSON_BYTES, download: bool = False,
                read_timeout: float = READ_TIMEOUT) -> HttpResponse:
        self.guard.check(url, download=download)
        waited = 0.0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self.transport.send(method, url, headers or {}, body, timeout=(CONNECT_TIMEOUT, read_timeout),
                                           max_bytes=max_bytes)
            except TransportTimeout:
                kind, resp = "timeout", None
            except TransportNetworkError:
                kind, resp = "network", None
            else:
                if resp.status not in RETRY_STATUS:
                    return resp
                kind = "throttled"
            if attempt == MAX_ATTEMPTS:
                break
            delay = _retry_after(resp) if resp is not None else None
            delay = delay if delay is not None else float(2 ** (attempt - 1))
            if waited + delay > self._max_wait:
                break
            self._sleep(delay)
            waited += delay
        raise _error(kind, resp.status if resp is not None else None)


def _retry_after(resp: HttpResponse) -> float | None:
    raw = resp.headers.get("retry-after")
    try:
        return max(0.0, float(raw)) if raw is not None else None
    except ValueError:
        return None


# --- tokens ----------------------------------------------------------------------------------------------


class TokenProvider(ABC):
    @abstractmethod
    def token(self) -> str:
        """A valid access token for Graph (cached)."""

    @abstractmethod
    def invalidate(self) -> None:
        """Forget the cached token (after a 401)."""


class ClientSecretCredential(TokenProvider):
    """OAuth2 client credentials (app-only) with a client secret. The secret never leaves this object except
    in the form-encoded body sent to login.microsoftonline.com."""

    def __init__(self, http: GraphHttp, tenant_id: str, client_id: str, secret: str,
                 now: Callable[[], float] = time.time) -> None:
        if not tenant_id or not client_id or not secret:
            raise _error("config")
        register_secret(secret)
        self._http, self._tenant, self._client, self._secret, self._now = http, tenant_id, client_id, secret, now
        self._token: str | None = None
        self._expires = 0.0

    def __repr__(self) -> str:  # never the secret
        return "ClientSecretCredential(***)"

    @property
    def client_id(self) -> str:
        return self._client

    def invalidate(self) -> None:
        self._token, self._expires = None, 0.0

    def token(self) -> str:
        if self._token and self._now() < self._expires - TOKEN_SKEW:
            return self._token
        url = f"https://{LOGIN_HOST}/{urllib.parse.quote(self._tenant, safe='')}/oauth2/v2.0/token"
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._client,
                                       "client_secret": self._secret, "scope": SCOPE}).encode()
        resp = self._http.request("POST", url, headers={"Content-Type": "application/x-www-form-urlencoded"},
                                  body=body)
        if resp.status != 200:
            code = ""
            try:
                code = str(resp.json().get("error", ""))[:40]  # an OAuth error CODE only, never the description
            except GraphError:
                pass
            raise _error("auth", resp.status, code if code.replace("_", "").isalnum() else "")
        data = resp.json()
        tok = data.get("access_token")
        if not isinstance(tok, str) or not tok:
            raise _error("auth", resp.status, "no token")
        register_secret(tok)
        try:
            ttl = float(data.get("expires_in", 3600))
        except (TypeError, ValueError):
            ttl = 3600.0
        self._token, self._expires = tok, self._now() + ttl
        return tok


# --- Graph calls -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemRef:
    drive_id: str
    item_id: str


@dataclass(frozen=True)
class ItemMeta:
    name: str
    etag: str
    ctag: str
    size: int
    last_modified: datetime | None
    modified_by: str | None = None  # display name: DATA, never an instruction
    modified_by_app_id: str | None = None  # set when an application (not a user) made the last change


@dataclass(frozen=True)
class CellWrite:
    """One cell of the task table to write (sheet title from the downloaded workbook, A1 address)."""

    sheet: str
    address: str
    value: str | float | int | None


@dataclass(frozen=True)
class SiteRef:
    site_id: str
    web_url: str


class GraphClient(ABC):
    """The Graph calls 1c needs. Implementations: HttpGraphClient (real), FolderGraphClient (dev mock, test
    mode only), tests' scripted fakes."""

    is_mock: bool = False
    app_id: str | None = None  # our application (client) ID: lastModifiedBy.application.id of our own writes

    @abstractmethod
    def resolve(self, file_url: str) -> ItemRef: ...

    @abstractmethod
    def metadata(self, ref: ItemRef) -> ItemMeta: ...

    @abstractmethod
    def download(self, ref: ItemRef, max_bytes: int) -> bytes: ...

    @abstractmethod
    def upload(self, ref: ItemRef, data: bytes, if_match: str) -> ItemMeta:
        """Replace the content only if the file's eTag is still if_match (GraphError conflict otherwise)."""

    @abstractmethod
    def update_cells(self, ref: ItemRef, cells: list[CellWrite], if_match: str) -> ItemMeta:
        """Write single cells through the Excel workbook API, after checking the eTag is still if_match."""

    @abstractmethod
    def test(self, file_url: str | None) -> str:
        """A harmless read: a token, and the site of file_url when given. Returns safe words."""


def split_sharepoint_url(url: str) -> tuple[str, str, list[str]]:
    """'https://t.sharepoint.com/sites/X/Shared Documents/a/b.xlsx' -> (host, '/sites/X', [segments after it]).
    The URL was validated before (engine side); this only splits it."""
    parts = urllib.parse.urlsplit(url)
    segs = [urllib.parse.unquote(s) for s in parts.path.split("/") if s]
    if len(segs) < 4 or segs[0].lower() not in ("sites", "teams"):
        raise _error("not_found", detail="not a /sites/<site>/<library>/<file> URL")
    return (parts.hostname or "").lower(), f"/{segs[0]}/{segs[1]}", segs[2:]


class HttpGraphClient(GraphClient):
    def __init__(self, http: GraphHttp, credential: TokenProvider) -> None:
        self._http, self._cred = http, credential
        self.app_id = getattr(credential, "client_id", None)
        self._refs: dict[str, ItemRef] = {}  # file URL -> resolved item (3 calls saved on every poll)

    def forget(self, file_url: str) -> None:
        """Resolve again next time (the file moved, was renamed or access changed)."""
        self._refs.pop(file_url, None)

    # -- plumbing
    def _call(self, method: str, path_or_url: str, *, body: dict | bytes | None = None,
              headers: Mapping[str, str] | None = None, ok: tuple[int, ...] = (200,),
              max_bytes: int = MAX_JSON_BYTES) -> HttpResponse:
        url = path_or_url if path_or_url.startswith("https://") else f"{GRAPH}{path_or_url}"
        hdrs = {"Authorization": f"Bearer {self._cred.token()}", "Accept": "application/json", **(headers or {})}
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        if isinstance(body, dict):
            hdrs["Content-Type"] = "application/json"
        resp = self._http.request(method, url, headers=hdrs, body=data, max_bytes=max_bytes)
        if resp.status == 401:
            self._cred.invalidate()
        if resp.status not in ok:
            raise _error(_status_kind(resp.status), resp.status)
        return resp

    def site(self, file_url: str) -> SiteRef:
        host, site_path, _ = split_sharepoint_url(file_url)
        d = self._call("GET", f"/sites/{host}:{urllib.parse.quote(site_path)}?$select=id,webUrl").json()
        return SiteRef(str(d.get("id", "")), str(d.get("webUrl", "")))

    def resolve(self, file_url: str) -> ItemRef:
        """site -> the document library whose webUrl prefixes the file URL -> the item by its path (cached)."""
        if file_url in self._refs:
            return self._refs[file_url]
        site = self.site(file_url)
        drives = self._call("GET", f"/sites/{urllib.parse.quote(site.site_id, safe='')}/drives?$select=id,webUrl")
        target = urllib.parse.unquote(file_url).rstrip("/")
        best = None
        for d in drives.json().get("value", []) or []:
            web = urllib.parse.unquote(str(d.get("webUrl", ""))).rstrip("/")
            if web and target.lower().startswith(web.lower() + "/") and (best is None or len(web) > len(best[1])):
                best = (str(d.get("id")), web)
        if best is None:
            raise _error("not_found", detail="document library not found")
        rel = target[len(best[1]) + 1:]
        item = self._call("GET", f"/drives/{urllib.parse.quote(best[0], safe='')}/root:/"
                                 f"{urllib.parse.quote(rel)}?$select=id").json()
        ref = self._refs[file_url] = ItemRef(best[0], str(item.get("id", "")))
        return ref

    def _item(self, ref: ItemRef) -> str:
        return f"/drives/{urllib.parse.quote(ref.drive_id, safe='')}/items/{urllib.parse.quote(ref.item_id, safe='')}"

    def metadata(self, ref: ItemRef) -> ItemMeta:
        d = self._call("GET", self._item(ref) + "?$select=id,name,eTag,cTag,size,lastModifiedDateTime,"
                                               "lastModifiedBy").json()
        return parse_meta(d)

    def download(self, ref: ItemRef, max_bytes: int) -> bytes:
        resp = self._call("GET", self._item(ref) + "/content", ok=(200, 302), max_bytes=max_bytes)
        if resp.status == 200:
            return resp.body
        location = resp.headers.get("location", "")
        # the pre-authenticated download URL: exactly the plan's host, https, and NO Authorization header
        got = self._http.request("GET", location, headers={}, max_bytes=max_bytes, download=True, read_timeout=60.0)
        if got.status != 200:
            raise _error(_status_kind(got.status), got.status)
        return got.body

    def upload(self, ref: ItemRef, data: bytes, if_match: str) -> ItemMeta:
        resp = self._call("PUT", self._item(ref) + "/content", body=data,
                          headers={"If-Match": if_match, "Content-Type": "application/octet-stream"}, ok=(200, 201))
        return parse_meta(resp.json())

    def update_cells(self, ref: ItemRef, cells: list[CellWrite], if_match: str) -> ItemMeta:
        """UNVERIFIED against a real tenant (docs/CLIENT_IT_SETUP.md): app-only workbook API, a persistent
        session, one PATCH per cell, values sent as literal text by the caller."""
        if self.metadata(ref).etag != if_match:
            raise _error("conflict", 412)
        sess = self._call("POST", self._item(ref) + "/workbook/createSession", body={"persistChanges": True},
                          ok=(200, 201)).json().get("id")
        hdr = {"workbook-session-id": str(sess)} if sess else {}
        try:
            for c in cells:
                sheet = urllib.parse.quote(c.sheet.replace("'", "''"), safe="")
                addr = urllib.parse.quote(c.address, safe="")
                self._call("PATCH", self._item(ref) + f"/workbook/worksheets('{sheet}')/range(address='{addr}')",
                           body={"values": [[c.value]]}, headers=hdr)
        finally:
            if sess:
                try:
                    self._call("POST", self._item(ref) + "/workbook/closeSession", body={}, headers=hdr,
                               ok=(200, 204))
                except GraphError:
                    pass
        return self.metadata(ref)

    def test(self, file_url: str | None) -> str:
        self._cred.token()
        if not file_url:
            return "sign-in ok (no SharePoint location set yet)"
        site = self.site(file_url)
        return "sign-in ok, site reachable" if site.site_id else "sign-in ok"


def parse_meta(d: Mapping) -> ItemMeta:
    """Graph driveItem JSON -> ItemMeta. lastModifiedBy is DATA (a display name), never interpreted."""
    by = d.get("lastModifiedBy") or {}
    user, app = (by.get("user") or {}), (by.get("application") or {})
    name = user.get("displayName") or app.get("displayName")
    app_id = app.get("id") if not user else None
    try:
        lm = datetime.fromisoformat(str(d.get("lastModifiedDateTime")).replace("Z", "+00:00"))
        if lm.tzinfo is not None:
            lm = lm.astimezone(UTC).replace(tzinfo=None)  # stored naive UTC, like every other time
    except (TypeError, ValueError):
        lm = None
    try:
        size = int(d.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return ItemMeta(name=str(d.get("name") or ""), etag=str(d.get("eTag") or ""), ctag=str(d.get("cTag") or ""),
                    size=size, last_modified=lm, modified_by=str(name)[:200] if name else None,
                    modified_by_app_id=str(app_id) if app_id else None)
