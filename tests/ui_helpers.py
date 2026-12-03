"""AppTest helpers for the role / admin-password gate (ui/guard.py)."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest

from conftest import ADMIN_PW
from cutover.ui.guard import SESSION_KEY, unlock_token


def as_viewer(at: AppTest, role: str, *, email: str | None = None, stream: str | None = None,
              unlocked: bool = False) -> AppTest:
    at.session_state["viewer_role"] = role
    if email:
        at.session_state["viewer_email"] = email
    if stream:
        at.session_state["viewer_stream"] = stream
    if unlocked:
        at.session_state[SESSION_KEY] = unlock_token(ADMIN_PW)
    return at


def manager(path: str, timeout: int = 30) -> AppTest:
    """A page opened as an unlocked Cutover Manager (allowed to press write buttons)."""
    return as_viewer(AppTest.from_file(path, default_timeout=timeout), "Cutover Manager", unlocked=True)
