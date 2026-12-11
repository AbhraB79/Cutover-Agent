"""Typed configuration loaded only from environment variables.

WHY: one validated place for every setting means a typo in .env fails fast at
startup instead of silently misbehaving mid-cutover. Defaults mirror .env.example
and are the SAFE values (DRY_RUN on, mock mail), so a missing variable can never
turn on real sending by accident.
"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MASK = "****"


class Settings(BaseSettings):
    """All runtime settings. Field names map case-insensitively to env vars."""

    # No env_file on purpose: docker compose injects .env; tests use monkeypatched env.
    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore")

    # --- secrets ---
    anthropic_api_key: SecretStr = SecretStr("")

    # --- models ---
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_model_fast: str = "claude-haiku-5-5"

    # --- providers ---
    plan_provider: str = "excel"
    mail_provider: str = "mock"
    chat_provider: str = "mock"
    directory_provider: str = "excel"
    dry_run: bool = True
    allowlist_emails: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- real mailbox ---
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(465, gt=0, lt=65536)
    imap_host: str = "imap.gmail.com"
    imap_folder: str = "cutover-poc"
    mail_user: str = ""
    mail_password: SecretStr = SecretStr("")
    # Phase 9: shared password for Cutover Manager write actions in the PoC UI (no login yet).
    # Empty = all UI write actions are disabled.
    ui_admin_password: SecretStr = SecretStr("")
    # v0.23 Admin tab: its OWN password (never the Cutover Manager's). Empty = the Admin tab stays locked.
    admin_password: SecretStr = SecretStr("")
    # v0.23 secret store: Fernet key (cryptography) that encrypts client secrets in the DB.
    # Empty or invalid = the secret store is locked (fail closed). Later: Azure Key Vault.
    secrets_encryption_key: SecretStr = SecretStr("")
    mail_from_name: str = "SAP Cutover Agent (PoC)"
    # Named in the banner at the top of every real email ("... run by <owner>"); empty = MAIL_USER.
    mail_owner_name: str = ""
    # Only the topmost Authentication-Results header from this server is trusted (SPF/DKIM).
    imap_authserv_id: str = "mx.google.com"
    email_subject_prefix: str = "[PoC] "
    max_outbound_per_hour: int = Field(20, ge=0)

    # --- paths ---
    database_url: str = "sqlite:////data/cutover.db"
    plan_path: str = "/data/plan/cutover_plan.xlsx"
    # v0.23 FileStore root (client logo). Local folder now; Azure Blob / Files later (adapters/file_store.py).
    file_store_dir: str = Field("/data/files", min_length=1)

    # --- v0.26 Microsoft Graph (SharePoint plan source; shared with 1e Graph mail) ---
    # real: HTTPS to login.microsoftonline.com / graph.microsoft.com, only once the Admin configured a connection.
    # mock: TEST-ONLY FolderGraphClient serving files from MS_MOCK_DIR; refused unless mail and chat are mock
    # and DRY_RUN is true (adapters/graph_mock.mock_refusal). Never Admin-editable (PROTECTED).
    ms_graph_mode: Literal["real", "mock"] = "real"
    ms_mock_dir: str = Field("/data/mock-sharepoint", min_length=1)
    # SharePoint write-back mechanism (only used when the Admin turned write-back on; default off):
    # range = Excel range update through Graph (keeps the workbook untouched); upload = download, edit the three
    # cells with openpyxl, conditional upload (fallback; re-saves the workbook). PROTECTED.
    plan_writeback_mode: Literal["range", "upload"] = "range"

    # --- behaviour ---
    timezone: str = "Asia/Kolkata"
    day_hours: float = Field(24, gt=0, le=24)
    # true: any unknown predecessor / cycle / duplicate Task ID fails the whole import;
    # false: affected tasks (and their dependents) are quarantined, the rest imports
    import_strict: bool = False
    # Phase 12 summary tasks: optional plan columns, matched by header name (case/space-insensitive)
    plan_parent_column: str = Field("Parent Task ID", min_length=1)
    plan_completion_mode_column: str = Field("Completion Mode", min_length=1)
    # Phase 18: optional, INFORMATION ONLY plan columns (never affect readiness, emails, follow-ups, forecast)
    plan_reviewed_column: str = Field("Reviewed", min_length=1)
    plan_category_column: str = Field("Category", min_length=1)
    poll_interval_seconds: int = Field(30, gt=0)
    no_response_minutes: int = Field(20, gt=0)
    reminder_interval_min: int = Field(30, gt=0)
    max_reminders: int = Field(2, ge=0)
    teams_chat_overdue_min: int = Field(30, gt=0)
    confidence_threshold: float = Field(0.80, ge=0.0, le=1.0)
    forecast_slip_threshold_min: int = Field(30, ge=0)
    # Phase 18: "Due next" window of the Dashboard's Progress by stream (display only)
    due_soon_minutes: int = Field(120, ge=1, le=10080)
    forecast_min_remaining_min: int = Field(15, ge=0)
    escalation_step_min: int = Field(30, gt=0)
    dashboard_email_interval_min: int = Field(60, gt=0)
    dashboard_url: str = ""  # optional link in the FR-13 dashboard email
    # FR-11 forecast anchor: a root task (no planned start, no predecessors) starts here.
    # Local time in TIMEZONE, e.g. 2026-12-05T08:00. Empty = such tasks "cannot forecast".
    cutover_start: datetime | None = None
    # Release gate (fix-no-release-before-cutover-start): no task is released or emailed before the
    # effective cutover start (Test lab setting or CUTOVER_START). false = today's earlier behaviour.
    # Read only in task_repo.release_gates(). No effective start set = no gate either way.
    release_gate_cutover_start: bool = True
    # Review gate (feat-review-gate): a task is released only when the plan's Reviewed value is Yes, IF the
    # last imported plan has a Reviewed column (app_state plan_has_reviewed_column). false = no review gate.
    # Read only in task_repo.release_gates().
    release_gate_reviewed: bool = True
    # Escalations (FR-08), blocked/backup copies go here; must also be in ALLOWLIST_EMAILS.
    cutover_manager_email: str = ""

    # --- LLM (reply classification) ---
    llm_timeout_seconds: float = Field(30, gt=0)
    llm_max_retries: int = Field(3, ge=0, le=10)
    llm_max_tokens: int = Field(2048, ge=256)

    @field_validator("cutover_manager_email", "mail_user")
    @classmethod
    def _lower_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("allowlist_emails", mode="before")
    @classmethod
    def _split_emails(cls, value: Any) -> list[str]:
        """Accept 'a@x.com,b@y.com'; normalise so exact-match checks are reliable."""
        if value is None or value == "":
            return []
        items = value.split(",") if isinstance(value, str) else list(value)
        return [e.strip().lower() for e in items if e and e.strip()]

    @field_validator("cutover_start", mode="before")
    @classmethod
    def _empty_is_none(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown TIMEZONE {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def cutover_start_at(self) -> datetime | None:
        """CUTOVER_START as an aware datetime (a value without offset is local TIMEZONE time)."""
        if self.cutover_start is None:
            return None
        if self.cutover_start.tzinfo is None:
            return self.cutover_start.replace(tzinfo=self.tz)
        return self.cutover_start.astimezone(self.tz)

    def masked_dict(self) -> dict[str, str]:
        """Settings as display strings with secrets hidden (for UI and logs)."""
        out: dict[str, str] = {}
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                shown = MASK if value.get_secret_value() else "(not set)"
            elif name in ("mail_user", "cutover_manager_email"):
                shown = _mask_email(value)
            elif name == "database_url":
                shown = _mask_url_password(value)
            elif name == "allowlist_emails":  # addresses are personal data: count + masked
                shown = f"{len(value)} address(es): " + ", ".join(_mask_email(v) for v in value) if value else "(empty)"
            elif isinstance(value, list):
                shown = ", ".join(value)
            elif value is None:
                shown = "(not set)"
            else:
                shown = str(value)
            out[name.upper()] = shown
        return out


def _mask_email(value: str) -> str:
    """Show only enough of the mailbox address to recognise it."""
    if not value:
        return "(not set)"
    local, _, domain = value.partition("@")
    return f"{local[:2]}{MASK}@{domain}" if domain else MASK


def _mask_url_password(url: str) -> str:
    """Hide a password in e.g. postgresql://user:pass@host/db (future PostgreSQL)."""
    scheme, sep, rest = url.partition("://")
    creds, at, host = rest.rpartition("@")
    if not sep or not at or ":" not in creds:
        return url
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:{MASK}@{host}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once."""
    return Settings()
