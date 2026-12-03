"""Task status vocabulary.

WHY a helper instead of '==': statuses come from Excel typed by people
('completed', ' Completed '). Comparing trimmed + case-insensitive avoids a
finished predecessor silently blocking its successors forever.
"""

from __future__ import annotations

NOT_STARTED = "Not Started"
IN_PROGRESS = "In Progress"
COMPLETED = "Completed"
BLOCKED = "Blocked"
ON_HOLD_MANAGER = "On Hold - Manager"
READY_NOTIFIED = "Ready - Notified"  # FR-03: assignee emailed, waiting for a reply

ALL_STATUSES: tuple[str, ...] = (
    NOT_STARTED, READY_NOTIFIED, IN_PROGRESS, COMPLETED, BLOCKED, ON_HOLD_MANAGER,
)


def _norm(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def is_status(value: str | None, status: str) -> bool:
    return _norm(value) == _norm(status)


def canonical(value: str | None) -> str | None:
    """'completed ' -> 'Completed'; unknown text -> None."""
    return next((s for s in ALL_STATUSES if is_status(value, s)), None)
