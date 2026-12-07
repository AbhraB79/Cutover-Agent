"""Which pages the navigation lists for a role (pure, tested).

Hiding a page here is cosmetic only: every restricted page also checks the role in its own
code (viewer.require_role), so a typed URL or a stale session is still refused.
"""

from __future__ import annotations

from dataclasses import dataclass

from cutover.engine.access import Role


@dataclass(frozen=True)
class PageSpec:
    path: str
    title: str
    icon: str
    roles: frozenset[Role] | None = None  # None = every role
    default: bool = False


PAGES = (
    PageSpec("views/dashboard.py", "Dashboard", ":material/dashboard:", default=True),
    PageSpec("views/chat.py", "Chat", ":material/chat:"),
    PageSpec("views/status.py", "Status", ":material/monitor_heart:", roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/plan.py", "Plan & Validation", ":material/fact_check:"),
    PageSpec("views/readiness.py", "Readiness", ":material/play_circle:"),
    # simulation testing is done by the cutover management team only (each page also calls require_role)
    PageSpec("views/inbox.py", "Simulated Inbox", ":material/mail:", roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/teams.py", "Simulated Teams", ":material/forum:", roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/audit.py", "Audit log", ":material/history:"),
    PageSpec("views/test_lab.py", "Test lab", ":material/science:", roles=frozenset({Role.CUTOVER_MANAGER})),
)


def pages_for(role: str | None) -> list[PageSpec]:
    """Pages to list for the stored viewer role; an unknown role counts as Assignee (least privilege)."""
    try:
        r = Role(role) if role else Role.ASSIGNEE
    except ValueError:
        r = Role.ASSIGNEE
    return [p for p in PAGES if p.roles is None or r in p.roles]
