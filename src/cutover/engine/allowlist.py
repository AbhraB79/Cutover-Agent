"""The effective allow-list (v0.23 Admin tab): ONE function decides which addresses may be mailed / read.

effective_allowlist(session, settings) is THE source:
- after the Admin applied an upload (latest allowlist_uploads row action 'replace'): the uploaded list;
- otherwise (no upload yet, or the latest row is 'revert_to_env'): ALLOWLIST_EMAILS from .env.
An empty effective list sends nothing (fail closed, as before). Roles never come from the upload: they
still come from the plan / People sheet.

Two read paths, both through effective_allowlist():
- live, with a session: OutboundGuard (reserve and send time) and the IMAP/SMTP adapter;
- resolve_settings(): the agent tick, UI pages and CLIs get Settings whose allowlist_emails IS the
  effective list, so pure code (handlers.decide, overdue_chat members) keeps reading
  outbound_guard.is_allowlisted(recipient, settings). With no upload, resolve_settings returns the SAME
  Settings object: nothing changes (tests/test_allowlist_effective.py).
tests/test_allowlist_effective.py also checks statically that `.allowlist_emails` is read nowhere else.

Assignees not on the list keep today's behaviour: their notification is 'skipped' (recorded once) and
is sent on a later tick once the address is on the effective list.

Upload (parse_upload, pure): the file is UNTRUSTED DATA. .xlsx only (zip; macros refused), size and
zip-expansion capped, read with openpyxl in read-only mode WITHOUT evaluating formulas (openpyxl never
evaluates; formula cells are refused). Only the first sheet and its email column are read. Nothing is
applied until apply_upload() (Admin only, with the version the preview was built on). Audit events and
the history hold counts and the uploader only, never addresses.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import AllowlistEntry, AllowlistUpload, Person, Task, record_event, utcnow_naive
from cutover.engine.admin_access import AdminActor, require_admin

SOURCE_ADMIN, SOURCE_ENV = "admin", "env"
ACTION_REPLACE, ACTION_REVERT = "replace", "revert_to_env"

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_ADDRESSES = 2000
MAX_ROWS = 5000
MAX_UNZIPPED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
HEADER_SCAN_ROWS = 10
HEADERS = ("Email", "Email ID", "Email Address", "E-mail")
_HEADER_KEYS = {" ".join(h.split()).casefold() for h in HEADERS}
SHOWN_VALUE_MAX = 60

# Strict, exact addresses only (no display names, quotes, comments, IP literals). Its characters are a
# subset of what the IMAP adapter can search for, so no valid address is silently dropped there.
_LOCAL = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
EMAIL_RE = re.compile(rf"^{_LOCAL}@{_LABEL}(?:\.{_LABEL})*\.[a-z]{{2,63}}$")


# --- the effective list --------------------------------------------------------------------------------


@dataclass(frozen=True)
class EffectiveAllowList:
    emails: frozenset[str]
    source: str  # SOURCE_ADMIN | SOURCE_ENV
    upload_id: int | None = None
    uploaded_utc: datetime | None = None
    uploaded_by: str | None = None

    def contains(self, address: str | None) -> bool:
        return bool(address) and address.strip().lower() in self.emails


def _latest(s: Session) -> AllowlistUpload | None:
    return s.scalars(select(AllowlistUpload).order_by(AllowlistUpload.id.desc()).limit(1)).first()


def effective_allowlist(s: Session, settings: Settings) -> EffectiveAllowList:
    """THE allow-list: the Admin upload once one is applied, else ALLOWLIST_EMAILS (.env)."""
    latest = _latest(s)
    if latest is None or latest.action != ACTION_REPLACE:
        return EffectiveAllowList(frozenset(settings.allowlist_emails), SOURCE_ENV,
                                  latest.id if latest else None, latest.uploaded_utc if latest else None,
                                  latest.uploaded_by if latest else None)
    emails = frozenset(s.scalars(select(AllowlistEntry.email)))
    return EffectiveAllowList(emails, SOURCE_ADMIN, latest.id, latest.uploaded_utc, latest.uploaded_by)


def current_version(s: Session) -> int:
    """Changes whenever the effective list's source or content changes (the latest upload row id)."""
    return s.scalar(select(func.max(AllowlistUpload.id))) or 0


def resolve_settings(s: Session, base: Settings) -> Settings:
    """Settings for this tick / page / CLI run. v0.24: a thin alias of engine.runtime_config.resolve_settings
    (allow-list AND plan file in force), kept so no existing caller changes."""
    from cutover.engine.runtime_config import resolve_settings as _resolve  # local: runtime_config imports us

    return _resolve(s, base)


def apply_allowlist(s: Session, base: Settings) -> Settings:
    """allowlist_emails = the effective list. No Admin upload in force -> the SAME object (identical
    behaviour to before v0.23)."""
    eff = effective_allowlist(s, base)
    if eff.source == SOURCE_ENV:
        return base
    return base.model_copy(update={"allowlist_emails": sorted(eff.emails)})


# --- upload parsing (pure) -----------------------------------------------------------------------------


@dataclass(frozen=True)
class InvalidRow:
    row: int  # spreadsheet row number
    value: str  # shortened display text of the cell (plain text, untrusted)
    reason: str


@dataclass(frozen=True)
class ParseResult:
    sha256: str
    rows_read: int = 0
    valid: tuple[str, ...] = ()
    invalid: tuple[InvalidRow, ...] = ()
    duplicates: int = 0
    error: str | None = None  # the whole file is refused

    @property
    def can_apply(self) -> bool:
        return self.error is None and len(self.valid) > 0


def _short(value: object) -> str:
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text if len(text) <= SHOWN_VALUE_MAX else text[: SHOWN_VALUE_MAX - 1] + "…"


def normalise(value: object) -> tuple[str | None, str | None]:
    """(address, None) or (None, reason) for one cell value."""
    if not isinstance(value, str):
        return None, "not text"
    if value.lstrip().startswith("="):
        return None, "formula not accepted"
    address = value.strip().lower()
    if len(address) > 254 or len(address.partition("@")[0]) > 64:
        return None, "too long"
    if not EMAIL_RE.match(address):
        return None, "not a valid email address"
    return address, None


def _check_zip(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile:
        return "not an .xlsx file (the content is not an Excel workbook)"
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
        return "the workbook is too large when unpacked"
    names = {i.filename for i in infos}
    if "[Content_Types].xml" not in names or not any(n.startswith("xl/") for n in names):
        return "not an .xlsx file (the content is not an Excel workbook)"
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        return "workbooks with macros are not accepted (save as .xlsx)"
    return None


def _cell_header(value: object) -> bool:
    return isinstance(value, str) and " ".join(value.split()).casefold() in _HEADER_KEYS


def parse_upload(data: bytes, filename: str) -> ParseResult:
    """Read the uploaded workbook (never applied here). The first sheet must have one of HEADERS."""
    import openpyxl  # local: only needed for uploads

    digest = hashlib.sha256(data).hexdigest()
    if not filename.lower().endswith(".xlsx"):
        return ParseResult(digest, error="only .xlsx files are accepted")
    if len(data) > MAX_UPLOAD_BYTES:
        return ParseResult(digest, error=f"the file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    if (bad := _check_zip(data)) is not None:
        return ParseResult(digest, error=bad)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception:  # noqa: BLE001 - any parser failure: refuse the file, never show parser text
        return ParseResult(digest, error="the workbook could not be read")
    try:
        if not wb.worksheets:
            return ParseResult(digest, error="the workbook has no sheet")
        return _parse_sheet(wb.worksheets[0], digest)
    except Exception:  # noqa: BLE001
        return ParseResult(digest, error="the workbook could not be read")
    finally:
        wb.close()


def _parse_sheet(ws, digest: str) -> ParseResult:  # noqa: ANN001 - openpyxl read-only worksheet
    rows = ws.iter_rows(values_only=True)
    col = header_row = None
    for i, row in enumerate(rows, start=1):
        hit = next((j for j, v in enumerate(row or ()) if _cell_header(v)), None)
        if hit is not None:
            col, header_row = hit, i
            break
        if i >= HEADER_SCAN_ROWS:
            break
    if col is None:
        return ParseResult(digest, error="no email column found: looked on the first sheet (first "
                                         f"{HEADER_SCAN_ROWS} rows) for a header named "
                                         + ", ".join(f'"{h}"' for h in HEADERS) + " (any letter case)")
    valid: list[str] = []
    seen: set[str] = set()
    invalid: list[InvalidRow] = []
    duplicates = rows_read = 0
    for n, row in enumerate(rows, start=header_row + 1):
        value = row[col] if row is not None and col < len(row) else None
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        rows_read += 1
        if rows_read > MAX_ROWS:
            return ParseResult(digest, error=f"more than {MAX_ROWS} filled rows; nothing was read")
        address, reason = normalise(value)
        if address is None:
            invalid.append(InvalidRow(n, _short(value), reason or "invalid"))
        elif address in seen:
            duplicates += 1
        else:
            seen.add(address)
            valid.append(address)
    if len(valid) > MAX_ADDRESSES:
        return ParseResult(digest, rows_read, error=f"more than {MAX_ADDRESSES} addresses; nothing was read")
    error = None if valid else "no valid email address in the file; nothing would change"
    return ParseResult(digest, rows_read, tuple(valid), tuple(invalid), duplicates, error)


# --- preview + apply -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Preview:
    parsed: ParseResult
    version: int  # current_version() the preview was built on
    current_source: str
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    cutover_manager_missing: bool = False
    people_missing: tuple[str, ...] = field(default=())  # plan assignees / People not on the new list

    @property
    def can_apply(self) -> bool:
        return self.parsed.can_apply


def plan_addresses(s: Session) -> set[str]:
    """Primary / backup assignees of live tasks plus the People sheet (for the preview warning only)."""
    emails = set(s.scalars(select(Task.primary_email).where(Task.removed.is_(False))))
    emails |= set(s.scalars(select(Task.backup_email).where(Task.removed.is_(False))))
    emails |= set(s.scalars(select(Person.email)))
    return {e.strip().lower() for e in emails if e and e.strip()}


def build_preview(s: Session, settings: Settings, parsed: ParseResult) -> Preview:
    """What apply_upload() would change. Reads only."""
    current = effective_allowlist(s, settings)
    new = set(parsed.valid)
    cm = settings.cutover_manager_email
    return Preview(parsed, current_version(s), current.source,
                   tuple(sorted(new - current.emails)) if parsed.can_apply else (),
                   tuple(sorted(current.emails - new)) if parsed.can_apply else (),
                   bool(parsed.can_apply and cm and cm not in new),
                   tuple(sorted(plan_addresses(s) - new)) if parsed.can_apply else ())


class AllowlistError(ValueError):
    """Refused (message safe to show)."""


def apply_upload(s: Session, admin: AdminActor, settings: Settings, preview: Preview, *,
                 acknowledged_cm_missing: bool = False) -> AllowlistUpload:
    """Replace the whole list with the previewed one (caller commits). Admin only."""
    require_admin(admin, settings)
    parsed = preview.parsed
    if not parsed.can_apply:
        raise AllowlistError(parsed.error or "nothing to apply")
    if current_version(s) != preview.version:
        raise AllowlistError("the allow-list changed since this preview; upload the file again")
    cm = settings.cutover_manager_email
    if cm and cm not in parsed.valid and not acknowledged_cm_missing:
        raise AllowlistError("the Cutover Manager's address is not on the new list; confirm you understand")
    current = effective_allowlist(s, settings)
    new = frozenset(parsed.valid)
    now = utcnow_naive()
    up = AllowlistUpload(uploaded_utc=now, uploaded_by=admin.audit_actor, action=ACTION_REPLACE,
                         file_sha256=parsed.sha256, rows_read=parsed.rows_read, valid_count=len(new),
                         invalid_count=len(parsed.invalid), duplicate_count=parsed.duplicates,
                         added_count=len(new - current.emails), removed_count=len(current.emails - new),
                         total_after=len(new))
    s.add(up)
    s.flush()
    s.execute(delete(AllowlistEntry))
    s.add_all(AllowlistEntry(email=e, upload_id=up.id, added_utc=now) for e in sorted(new))
    record_event(s, actor=admin.audit_actor, event_type="allowlist_replaced", sim_utc=now,
                 entity_type="allowlist", entity_id=str(up.id),
                 before={"source": current.source, "count": len(current.emails)},
                 after={"source": SOURCE_ADMIN, "count": len(new), "added": up.added_count,
                        "removed": up.removed_count, "invalid": up.invalid_count,
                        "duplicates": up.duplicate_count, "rows_read": up.rows_read},
                 reason="allow-list uploaded in the Admin tab")
    return up


def revert_to_env(s: Session, admin: AdminActor, settings: Settings) -> AllowlistUpload | None:
    """Go back to ALLOWLIST_EMAILS from .env (caller commits). None if .env is already in force."""
    require_admin(admin, settings)
    current = effective_allowlist(s, settings)
    if current.source == SOURCE_ENV:
        return None
    env = frozenset(settings.allowlist_emails)
    now = utcnow_naive()
    up = AllowlistUpload(uploaded_utc=now, uploaded_by=admin.audit_actor, action=ACTION_REVERT,
                         file_sha256=None, rows_read=0, valid_count=0, invalid_count=0, duplicate_count=0,
                         added_count=len(env - current.emails), removed_count=len(current.emails - env),
                         total_after=len(env))
    s.add(up)
    s.flush()
    s.execute(delete(AllowlistEntry))
    record_event(s, actor=admin.audit_actor, event_type="allowlist_reverted", sim_utc=now,
                 entity_type="allowlist", entity_id=str(up.id),
                 before={"source": SOURCE_ADMIN, "count": len(current.emails)},
                 after={"source": SOURCE_ENV, "count": len(env), "added": up.added_count,
                        "removed": up.removed_count},
                 reason="allow-list reverted to ALLOWLIST_EMAILS in the Admin tab")
    return up


def history(s: Session, limit: int = 20) -> list[AllowlistUpload]:
    return list(s.scalars(select(AllowlistUpload).order_by(AllowlistUpload.id.desc()).limit(limit)))


def template_xlsx() -> bytes:
    """A small sample workbook for the "Download template" button (example.com addresses only)."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Allow-list"
    ws.append(["Email", "Name (optional, ignored)"])
    ws.append(["first.person@example.com", "First Person"])
    ws.append(["second.person@example.com", "Second Person"])
    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 28
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
