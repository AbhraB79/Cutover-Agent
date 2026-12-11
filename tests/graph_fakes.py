"""TEST-ONLY Microsoft Graph fakes (v0.26). No network: FakeSharePoint is a scripted Transport that answers the
exact Graph URLs HttpGraphClient sends, for ONE file, with eTag/cTag, lastModifiedBy, the 302 download redirect,
If-Match (412), locks (423), throttling (429 + Retry-After) and the workbook range API.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

from cutover.adapters.graph_client import HttpResponse, Transport, TransportNetworkError, TransportTimeout

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-000000000000"
SECRET = "s3cr3t~Value.With_Chars-0123456789"
TOKEN_PREFIX = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.fake-access-token-"
HOST = "contoso.sharepoint.com"
FILE_URL = f"https://{HOST}/sites/Cutover/Shared Documents/Plans/cutover_plan.xlsx"
DRIVE_WEB = f"https://{HOST}/sites/Cutover/Shared%20Documents"
SITE_ID = "contoso.sharepoint.com,site-guid,web-guid"
DRIVE_ID = "b!drive-1"
ITEM_ID = "01ITEM"
DOWNLOAD_URL = f"https://{HOST}/_layouts/15/download.aspx?UniqueId=x&tempauth=PREAUTH"


def _json(status: int, data: dict, headers: dict | None = None) -> HttpResponse:
    return HttpResponse(status, {"content-type": "application/json", **(headers or {})}, json.dumps(data).encode())


@dataclass
class Sent:
    method: str
    url: str
    headers: dict
    body: bytes | None


@dataclass
class FakeSharePoint(Transport):
    """One SharePoint file behind Graph. Change `content` (or call edit_by_user) to simulate a person's edit."""

    content: bytes
    modified_by_user: str | None = None  # None = last write was our app
    writes: int = 0
    tokens_issued: int = 0
    locked: bool = False
    fail_next: list = field(default_factory=list)  # ("status", code, headers) | ("timeout",) | ("network",)
    token_status: int = 200
    log: list[Sent] = field(default_factory=list)
    # set to make the NEXT If-Match check see a different file (a person saved in between)
    edit_before_write: bytes | None = None

    # -- file state
    def sha(self) -> str:
        return hashlib.sha256(self.content).hexdigest()[:16]

    def etag(self) -> str:
        return f'"{{{self.sha()}}},{self.writes}"'

    def ctag(self) -> str:
        return f'"c:{{{self.sha()}}}"'

    def edit_by_user(self, data: bytes, who: str = "Pat Planner") -> None:
        self.content, self.modified_by_user, self.writes = data, who, self.writes + 1

    def meta(self) -> dict:
        by = ({"user": {"displayName": self.modified_by_user}} if self.modified_by_user
              else {"application": {"id": CLIENT, "displayName": "Cutover agent"}})
        return {"id": ITEM_ID, "name": "cutover_plan.xlsx", "eTag": self.etag(), "cTag": self.ctag(),
                "size": len(self.content), "lastModifiedDateTime": "2026-12-01T08:00:00Z", "lastModifiedBy": by}

    # -- transport
    def send(self, method, url, headers, body, *, timeout, max_bytes):  # noqa: ANN001, ANN201
        self.log.append(Sent(method, url, dict(headers), body))
        if self.fail_next and urllib.parse.urlsplit(url).hostname == "graph.microsoft.com":
            f = self.fail_next.pop(0)
            if f[0] == "timeout":
                raise TransportTimeout()
            if f[0] == "network":
                raise TransportNetworkError()
            return HttpResponse(f[1], {k.lower(): v for k, v in (f[2] if len(f) > 2 else {}).items()}, b"{}")
        parts = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(parts.path)
        if parts.hostname == "login.microsoftonline.com":
            return self._token(path, body)
        if parts.hostname == HOST:  # the pre-authenticated download URL
            assert "authorization" not in {k.lower() for k in headers}, "auth header sent to the download host"
            if len(self.content) > max_bytes:
                from cutover.adapters.graph_client import _error

                raise _error("too_large")
            return HttpResponse(200, {}, self.content)
        assert parts.hostname == "graph.microsoft.com", url
        auth = headers.get("Authorization", "")
        if not auth.startswith("Bearer " + TOKEN_PREFIX):
            return _json(401, {"error": {"code": "InvalidAuthenticationToken"}})
        return self._graph(method, path, headers, body)

    def _token(self, path: str, body: bytes | None) -> HttpResponse:
        form = urllib.parse.parse_qs((body or b"").decode())
        if self.token_status != 200 or form.get("client_secret") != [SECRET] or form.get("client_id") != [CLIENT] \
                or TENANT not in path:
            return _json(self.token_status if self.token_status != 200 else 401,
                         {"error": "invalid_client", "error_description": f"bad secret {SECRET} echo"})
        self.tokens_issued += 1
        return _json(200, {"access_token": f"{TOKEN_PREFIX}{self.tokens_issued}", "expires_in": 3600})

    def _graph(self, method: str, path: str, headers: dict, body: bytes | None) -> HttpResponse:
        p = path.removeprefix("/v1.0")
        if method == "GET" and p.startswith(f"/sites/{HOST}:/sites/Cutover"):
            return _json(200, {"id": SITE_ID, "webUrl": f"https://{HOST}/sites/Cutover"})
        if method == "GET" and p == f"/sites/{SITE_ID}/drives":
            return _json(200, {"value": [{"id": "b!other", "webUrl": f"https://{HOST}/sites/Cutover/Other"},
                                         {"id": DRIVE_ID, "webUrl": DRIVE_WEB}]})
        if method == "GET" and p == f"/drives/{DRIVE_ID}/root:/Plans/cutover_plan.xlsx":
            return _json(200, {"id": ITEM_ID})
        item = f"/drives/{DRIVE_ID}/items/{ITEM_ID}"
        if method == "GET" and p == item:
            return _json(200, self.meta())
        if method == "GET" and p == item + "/content":
            return HttpResponse(302, {"location": DOWNLOAD_URL}, b"")
        if method == "PUT" and p == item + "/content":
            return self._write(headers.get("If-Match"), lambda: setattr(self, "content", body or b""))
        if method == "POST" and p == item + "/workbook/createSession":
            return _json(201, {"id": "sess-1"})
        if method == "POST" and p == item + "/workbook/closeSession":
            return HttpResponse(204, {}, b"")
        m = re.fullmatch(re.escape(item) + r"/workbook/worksheets\('(.+)'\)/range\(address='(.+)'\)", p)
        if method == "PATCH" and m:
            if self.locked:
                return _json(423, {})
            values = json.loads(body or b"{}").get("values", [[None]])
            self._set_cell(m.group(1).replace("''", "'"), m.group(2), values[0][0])
            return _json(200, {})
        return _json(404, {"error": {"code": "itemNotFound"}})

    def _write(self, if_match: str | None, apply) -> HttpResponse:  # noqa: ANN001
        if self.edit_before_write is not None:
            self.edit_by_user(self.edit_before_write)
            self.edit_before_write = None
        if self.locked:
            return _json(423, {})
        if if_match != self.etag():
            return _json(412, {"error": {"code": "resourceModified"}})
        apply()
        self.modified_by_user, self.writes = None, self.writes + 1
        return _json(200, self.meta())

    def _set_cell(self, sheet: str, address: str, value) -> None:  # noqa: ANN001
        wb = openpyxl.load_workbook(io.BytesIO(self.content))
        cell = wb[sheet][address]
        if isinstance(value, str) and value.startswith("'"):
            value = value[1:]  # Excel: a leading apostrophe = literal text (the apostrophe is not stored)
        cell.value = value
        if isinstance(value, str):
            cell.data_type = "s"
        out = io.BytesIO()
        wb.save(out)
        self.content, self.modified_by_user, self.writes = out.getvalue(), None, self.writes + 1

    # -- helpers for tests
    def graph_calls(self, method: str | None = None) -> list[Sent]:
        return [x for x in self.log if (method is None or x.method == method)
                and urllib.parse.urlsplit(x.url).hostname == "graph.microsoft.com"]


def sample_bytes() -> bytes:
    from plan_helpers import SAMPLE_PLAN

    return Path(SAMPLE_PLAN).read_bytes()
