"""Cutover Manager access (v0.27): THE server-side check for every Cutover Manager write.

Separation of duties: the Admin (client IT) configures the client (branding, allow-list, Microsoft connection,
secrets) but can never point the agent at a plan or switch write-back on; the Cutover Manager runs the cutover
(plan source, write-back, external-change acknowledgement) but can never change an Admin setting. Each side has
its own actor type and its own require_* check, called FIRST in every writer (tests/test_admin_access.py
ADMIN_WRITERS / CM_WRITERS).

Password: UI_ADMIN_PASSWORD (the existing Cutover Manager unlock of ui/guard). Empty = nobody is the Cutover
Manager (fail closed). The token is the same HMAC the UI session already keeps (context "cutover-ui-admin"),
which differs from the Admin context, so an Admin token never passes here and the reverse, even if both
passwords are equal.

WHY re-verify in the engine: the page checks the role and the unlock, but a hand-built actor, a stale session
after a password change, an AdminActor or a Principal of any role is refused here again.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field

from cutover.config import Settings

CM_LABEL = "Cutover Manager"
_CONTEXT = b"cutover-ui-admin"  # the Cutover Manager unlock context (ui/guard); differs from admin_access


class CutoverManagerAccessError(PermissionError):
    """The caller is not a verified (unlocked) Cutover Manager."""


def cm_token(password: str) -> str:
    """What the UI session keeps after a correct UI_ADMIN_PASSWORD (never the password itself)."""
    return hmac.new(password.encode(), _CONTEXT, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class CutoverManagerActor:
    """A verified Cutover Manager. `token` is re-checked by require_cutover_manager() on every write."""

    token: str = field(repr=False)
    label: str = CM_LABEL

    @property
    def audit_actor(self) -> str:
        return f"ui:{self.label}"


def verify_token(token: str | None, settings: Settings) -> CutoverManagerActor | None:
    """A CutoverManagerActor for a session token that matches the current UI_ADMIN_PASSWORD, else None."""
    password = settings.ui_admin_password.get_secret_value()
    if not password or not token:
        return None
    if not hmac.compare_digest(token, cm_token(password)):
        return None
    return CutoverManagerActor(token=token)


def require_cutover_manager(actor: object, settings: Settings) -> CutoverManagerActor:
    """Raise CutoverManagerAccessError unless `actor` is a CutoverManagerActor whose token matches now."""
    if not isinstance(actor, CutoverManagerActor):
        raise CutoverManagerAccessError("Cutover Manager only")
    if verify_token(actor.token, settings) is None:
        raise CutoverManagerAccessError("Cutover Manager only (not unlocked, or UI_ADMIN_PASSWORD is not set)")
    return actor
