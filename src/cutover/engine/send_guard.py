"""Last check before a REAL email leaves the building (golden rule 6). Pure function.

Called only for providers with is_real=True (SMTP now, Graph later). The mock
never delivers anything, so it is not guarded here (approved decision), but the
allow-list is still applied to every provider by the notifier.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from cutover.config import Settings


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str | None = None
    auto_pause: bool = False  # True -> caller must set the global pause flag


def is_allowlisted(recipient: str, settings: Settings) -> bool:
    """Exact address match (case-insensitive); no domains or wildcards."""
    return recipient.strip().lower() in settings.allowlist_emails


def check_real_send(
    recipient: str,
    *,
    settings: Settings,
    paused: bool,
    clock_offset: timedelta,
    sent_last_hour: int,
) -> GuardDecision:
    if paused:
        return GuardDecision(False, "global pause is on")
    if settings.dry_run:
        return GuardDecision(False, "DRY_RUN is on")
    if clock_offset != timedelta(0):
        return GuardDecision(False, f"simulated clock offset is {clock_offset}; real sends need real time")
    if not is_allowlisted(recipient, settings):
        return GuardDecision(False, "recipient not in ALLOWLIST_EMAILS")
    if sent_last_hour >= settings.max_outbound_per_hour:
        return GuardDecision(
            False,
            f"MAX_OUTBOUND_PER_HOUR={settings.max_outbound_per_hour} reached ({sent_last_hour} sent in the last hour)",
            auto_pause=True,
        )
    return GuardDecision(True)
