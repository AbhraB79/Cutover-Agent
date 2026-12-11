"""Which pages the navigation lists for a role (pure, tested).

Hiding a page here is cosmetic only: every restricted page also checks the role in its own
code (viewer.require_role), so a typed URL or a stale session is still refused.
"""

from __future__ import annotations

from dataclasses import dataclass

from cutover.engine.access import Role
from cutover.engine.admin_access import ADMIN_VIEWER


@dataclass(frozen=True)
class PageSpec:
    path: str
    title: str
    icon: str
    roles: frozenset[Role] | None = None  # None = every role
    default: bool = False
    admin_only: bool = False  # v0.23: listed ONLY for the Admin viewer (never for a plan role)


PAGES = (
    PageSpec("views/dashboard.py", "Dashboard", ":material/dashboard:", default=True),
    PageSpec("views/chat.py", "Chat", ":material/chat:"),
    PageSpec("views/status.py", "Status", ":material/monitor_heart:", roles=frozenset({Role.CUTOVER_MANAGER})),
    # v0.27 separation of duties: the plan source + write-back (moved from Admin); the page calls require_role
    PageSpec("views/production_cutover.py", "Production Cutover", ":material/rocket_launch:",
             roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/plan.py", "Plan & Validation", ":material/fact_check:"),
    PageSpec("views/readiness.py", "Readiness", ":material/play_circle:"),
    # simulation testing is done by the cutover management team only (each page also calls require_role)
    PageSpec("views/inbox.py", "Simulated Inbox", ":material/mail:", roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/teams.py", "Simulated Teams", ":material/forum:", roles=frozenset({Role.CUTOVER_MANAGER})),
    PageSpec("views/audit.py", "Audit log", ":material/history:"),
    PageSpec("views/test_lab.py", "Test lab", ":material/science:", roles=frozenset({Role.CUTOVER_MANAGER})),
    # v0.23 Client Configurability: the Admin sees ONLY this page; the page calls viewer.require_admin_page
    PageSpec("views/admin.py", "Admin", ":material/admin_panel_settings:", admin_only=True),
)


def pages_for(role: str | None) -> list[PageSpec]:
    """Pages to list for the stored viewer role; an unknown role counts as Assignee (least privilege).
    The Admin viewer gets only the admin_only pages; no plan role ever gets one."""
    if role == ADMIN_VIEWER:
        return [p for p in PAGES if p.admin_only]
    try:
        r = Role(role) if role else Role.ASSIGNEE
    except ValueError:
        r = Role.ASSIGNEE
    return [p for p in PAGES if not p.admin_only and (p.roles is None or r in p.roles)]
