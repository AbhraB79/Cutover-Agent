"""Admin access (v0.23, Client Configurability 1a): THE server-side check for every Admin write.

Admin is NOT a plan role (engine.access.Role): Role also validates the People sheet and drives the
task/chat gates, so an Admin viewer sees no task data and gets no chat tools at all. The Admin
configures the client (branding, allow-list, later secrets); the Cutover Manager runs the cutover.

Separate password: ADMIN_PASSWORD (never UI_ADMIN_PASSWORD). Empty = nobody is Admin (fail closed).
The token is an HMAC with its own context string, so a Cutover Manager unlock can never pass as an
Admin unlock (and the reverse), even if both passwords happen to be equal.

WHY re-verify in the engine: the UI hides the tab and checks the session, but every write function
also calls require_admin(), which checks the token against the CURRENT password. An AdminActor built
by hand, a stale session after a password change, or a Principal of any plan role is refused.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field

from cutover.config import Settings

ADMIN_VIEWER = "Admin"  # the "Viewing as" choice; deliberately not an engine.access.Role
_CONTEXT = b"cutover-client-admin"  # differs from ui/guard's Cutover Manager context


class AdminAccessError(PermissionError):
    """The caller is not a verified Admin."""


def admin_token(password: str) -> str:
    """What the UI session keeps after a correct Admin password (never the password itself)."""
    return hmac.new(password.encode(), _CONTEXT, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class AdminActor:
    """A verified Admin. `token` is re-checked by require_admin() on every write."""

    token: str = field(repr=False)
    label: str = ADMIN_VIEWER

    @property
    def audit_actor(self) -> str:
        return f"ui:{self.label}"


def admin_configured(settings: Settings) -> bool:
    return bool(settings.admin_password.get_secret_value())


def verify_token(token: str | None, settings: Settings) -> AdminActor | None:
    """An AdminActor for a session token that matches the current ADMIN_PASSWORD, else None."""
    password = settings.admin_password.get_secret_value()
    if not password or not token:
        return None
    if not hmac.compare_digest(token, admin_token(password)):
        return None
    return AdminActor(token=token)


def check_password(entered: str, settings: Settings) -> str | None:
    """The session token for a correct Admin password, else None (constant-time compare)."""
    password = settings.admin_password.get_secret_value()
    if not password or not hmac.compare_digest(entered.encode(), password.encode()):
        return None
    return admin_token(password)


def require_admin(admin: object, settings: Settings) -> AdminActor:
    """Raise AdminAccessError unless `admin` is an AdminActor whose token matches ADMIN_PASSWORD now."""
    if not isinstance(admin, AdminActor):
        raise AdminAccessError("Admin only")
    if verify_token(admin.token, settings) is None:
        raise AdminAccessError("Admin only (not unlocked, or ADMIN_PASSWORD is not set)")
    return admin
