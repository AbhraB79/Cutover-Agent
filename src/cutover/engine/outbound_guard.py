"""OutboundGuard (Phase 9, M1): the last check immediately before ANY message leaves.

Every send path reserves its row first (notifications / chat_posts) with the full rules
(pause, allow-list, DRY_RUN, clock offset, hourly cap). Between that reservation and the
provider call, the Cutover Manager may have paused the agent, or settings may have
changed. So the only two places that call a provider - notifier.deliver() for email and
overdue_chat._post() for chats - call check_at_send() right before it, in a fresh
transaction. tests/test_outbound_guard.py checks statically that no other code calls a
provider's send / create_chat / post_message.

The hourly cap is NOT re-checked here: the reservation already counts toward it.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import is_paused
from cutover.engine.send_guard import is_allowlisted


def clock_offset(clock: Clock) -> timedelta:
    """SimulatedClock exposes offset(); a plain clock is real time."""
    get = getattr(clock, "offset", None)
    return get() if callable(get) else timedelta(0)


def check_at_send(s: Session, *, is_real: bool, recipients: list[str] | tuple[str, ...], settings: Settings,
                  clock: Clock) -> str | None:
    """None = go; otherwise the reason the message must not leave now."""
    if is_paused(s):
        return "global pause is on (set after the message was queued)"
    blocked = [r for r in recipients if not is_allowlisted(r, settings)]
    if blocked:
        return "recipient not in ALLOWLIST_EMAILS (changed after the message was queued)"
    if is_real:
        if settings.dry_run:
            return "DRY_RUN is on"
        if clock_offset(clock) != timedelta(0):
            return "simulated clock offset is not zero; real sends need real time"
    return None
