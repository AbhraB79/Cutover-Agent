"""Client settings store (v0.23 Admin tab): key/value settings the Admin may change at run time.

THE registry is EDITABLE: a key not listed there is never read from or written to the DB. 1a: the branding
keys; v0.24 (1b): plan.source_type and plan.location (written through engine/plan_location.py).
Precedence for a registered key: a VALID DB value, else the .env value (spec.env_field, if the key has
one), else the safe default. A DB value that fails validation is ignored (logged with the key only), so
a bad row can never switch anything on.

PROTECTED lists Settings that must never become Admin-editable (safety switches, providers, paths,
secrets, gates, thresholds); tests/test_client_settings.py proves no registry entry maps onto one.
Every change writes one audit event (actor, before/after) in the caller's transaction.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import ClientSetting, record_event, utcnow_naive
from cutover.engine.admin_access import AdminActor, require_admin

log = logging.getLogger(__name__)

BRANDING_NAME = "branding.name"
BRANDING_LOGO = "branding.logo"
# v0.24 (1b): where the plan comes from. Neither maps onto a Settings field: PLAN_PATH / PLAN_PROVIDER stay
# PROTECTED; plan.location only picks a file NAME inside the folder of PLAN_PATH (engine/plan_location.py).
PLAN_SOURCE_TYPE = "plan.source_type"
PLAN_LOCATION = "plan.location"
PLAN_SOURCE_TYPES = ("local",)  # 1c adds "sharepoint"
# v0.26 (1c): the Microsoft connection, shared by the SharePoint plan source and (1e) Graph mail. The client
# secret itself lives in the secret store (adapters/secret_store, name ms.client_secret), never here.
MS_TENANT_ID = "ms.tenant_id"
MS_CLIENT_ID = "ms.client_id"
MS_SECRET_EXPIRES = "ms.client_secret_expires"
_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PLAN_LOCATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,99}\.xlsx$", re.IGNORECASE)
NAME_MAX = 60
LOGO_KEY_RE = re.compile(r"^branding/logo-[0-9a-f]{64}\.png$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")

# Never Admin-editable (1a): safe defaults, providers, paths, secrets, gates, thresholds, trust anchors.
PROTECTED: frozenset[str] = frozenset({
    "dry_run", "mail_provider", "chat_provider", "plan_provider", "directory_provider",
    "database_url", "plan_path", "file_store_dir", "max_outbound_per_hour", "confidence_threshold",
    "release_gate_cutover_start", "release_gate_reviewed", "import_strict", "cutover_manager_email",
    "mail_user", "smtp_host", "smtp_port", "imap_host", "imap_folder", "imap_authserv_id",
    "ui_admin_password", "admin_password", "secrets_encryption_key", "anthropic_api_key", "mail_password",
    "allowlist_emails", "timezone", "cutover_start",
    "ms_graph_mode", "ms_mock_dir", "plan_writeback_mode",  # v0.26
})


class SettingError(ValueError):
    """Unknown key or invalid value (message safe to show)."""


def validate_name(value: str) -> str:
    """Client name: plain text, whitespace collapsed, no control/bidi characters, 1..NAME_MAX chars."""
    if not isinstance(value, str):
        raise SettingError("the client name must be text")
    if _CONTROL.search(value):
        raise SettingError("the client name contains control characters")
    clean = " ".join(value.split())
    if not clean:
        raise SettingError("the client name is empty (use Remove to clear it)")
    if len(clean) > NAME_MAX:
        raise SettingError(f"the client name is longer than {NAME_MAX} characters")
    return clean


def validate_logo_key(value: str) -> str:
    if not isinstance(value, str) or not LOGO_KEY_RE.match(value):
        raise SettingError("invalid logo reference")
    return value


def validate_plan_source_type(value: str) -> str:
    if value not in PLAN_SOURCE_TYPES:
        raise SettingError("only a local plan file is available in this phase")
    return value


def validate_plan_location(value: str) -> str:
    """A plain .xlsx file NAME inside the plan folder: never a path, never '..', no hidden or temp file."""
    if not isinstance(value, str) or not value:
        raise SettingError("choose a plan file")
    if _CONTROL.search(value) or "/" in value or "\\" in value or ".." in value:
        raise SettingError("the plan file must be a file name inside the plan folder, not a path")
    if not PLAN_LOCATION_RE.match(value):
        raise SettingError("the plan file name must be letters, digits, space, '_', '-' or '.', ending .xlsx")
    return value


def validate_tenant_id(value: str) -> str:
    """A directory (tenant) ID GUID, or a verified domain such as contoso.onmicrosoft.com (lower-cased)."""
    if not isinstance(value, str):
        raise SettingError("the tenant ID must be text")
    v = value.strip()
    if _GUID_RE.match(v):
        return v.lower()
    if _DOMAIN_RE.match(v.lower()):
        return v.lower()
    raise SettingError("the tenant ID must be a GUID or a domain such as contoso.onmicrosoft.com")


def validate_client_id(value: str) -> str:
    if not isinstance(value, str) or not _GUID_RE.match(value.strip()):
        raise SettingError("the client (application) ID must be a GUID")
    return value.strip().lower()


def validate_date(value: str) -> str:
    from datetime import date

    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise SettingError("the date must be YYYY-MM-DD")
    try:
        date.fromisoformat(value.strip())
    except ValueError:
        raise SettingError("the date must be YYYY-MM-DD") from None
    return value.strip()


@dataclass(frozen=True)
class SettingSpec:
    key: str
    label: str
    validate: Callable[[str], str]
    env_field: str | None = None  # Settings field used when the DB has no valid value
    default: str | None = None


EDITABLE: dict[str, SettingSpec] = {
    BRANDING_NAME: SettingSpec(BRANDING_NAME, "Client name", validate_name),
    BRANDING_LOGO: SettingSpec(BRANDING_LOGO, "Client logo", validate_logo_key),
    PLAN_SOURCE_TYPE: SettingSpec(PLAN_SOURCE_TYPE, "Plan source type", validate_plan_source_type, default="local"),
    PLAN_LOCATION: SettingSpec(PLAN_LOCATION, "Plan file (in the plan folder)", validate_plan_location),
    MS_TENANT_ID: SettingSpec(MS_TENANT_ID, "Microsoft tenant ID", validate_tenant_id),
    MS_CLIENT_ID: SettingSpec(MS_CLIENT_ID, "Microsoft client (application) ID", validate_client_id),
    MS_SECRET_EXPIRES: SettingSpec(MS_SECRET_EXPIRES, "Client secret expires on", validate_date),
}


def _spec(key: str) -> SettingSpec:
    spec = EDITABLE.get(key)
    if spec is None:
        raise SettingError("unknown setting")
    return spec


def resolve(db_value: str | None, env_value: str | None, default: str | None,
            validate: Callable[[str], str]) -> str | None:
    """THE precedence rule (pure): valid DB value > env value > default."""
    if db_value is not None:
        try:
            return validate(db_value)
        except SettingError:
            pass
    if env_value not in (None, ""):
        return env_value
    return default


def get_value(s: Session, settings: Settings, key: str) -> str | None:
    spec = _spec(key)
    row = s.get(ClientSetting, key)
    db_value = row.value if row is not None else None
    env_value = str(getattr(settings, spec.env_field)) if spec.env_field else None
    value = resolve(db_value, env_value, spec.default, spec.validate)
    if db_value is not None and value != db_value:
        log.warning("invalid client setting ignored", extra={"fields": {"event": "client_setting_invalid",
                                                                         "key": key}})
    return value


@dataclass(frozen=True)
class SettingRow:
    key: str
    label: str
    value: str | None
    updated_by: str | None
    updated_utc: datetime | None


def rows(s: Session, settings: Settings) -> list[SettingRow]:
    """Every editable key with its effective value and last change (for the Admin tab)."""
    out = []
    for key, spec in EDITABLE.items():
        row = s.get(ClientSetting, key)
        out.append(SettingRow(key, spec.label, get_value(s, settings, key),
                              row.updated_by if row else None, row.updated_utc if row else None))
    return out


def set_value(s: Session, admin: AdminActor, settings: Settings, key: str, value: str) -> str:
    """Validate and store (caller commits). Admin only; one audit event with before/after."""
    require_admin(admin, settings)
    spec = _spec(key)
    clean = spec.validate(value)
    row = s.get(ClientSetting, key)
    before = row.value if row is not None else None
    if before == clean:
        return clean
    now = utcnow_naive()
    if row is None:
        s.add(ClientSetting(key=key, value=clean, updated_by=admin.audit_actor, updated_utc=now))
    else:
        row.value, row.updated_by, row.updated_utc = clean, admin.audit_actor, now
    record_event(s, actor=admin.audit_actor, event_type="client_setting_changed", sim_utc=now,
                 entity_type="client_setting", entity_id=key, before={"value": before}, after={"value": clean},
                 reason="changed in the Admin tab")
    return clean


def clear_value(s: Session, admin: AdminActor, settings: Settings, key: str) -> str | None:
    """Remove the DB value (back to .env / default). Returns the removed value; caller commits."""
    require_admin(admin, settings)
    _spec(key)
    row = s.get(ClientSetting, key)
    if row is None:
        return None
    before = row.value
    s.delete(row)
    now = utcnow_naive()
    record_event(s, actor=admin.audit_actor, event_type="client_setting_changed", sim_utc=now,
                 entity_type="client_setting", entity_id=key, before={"value": before}, after={"value": None},
                 reason="removed in the Admin tab")
    return before
