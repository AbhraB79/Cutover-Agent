"""Who may act as the Cutover Manager in the PoC UI (Phase 9 H1, Phase 10b).

The PoC has no login: "Viewing as" is a picker, so on its own it protects nothing. Choosing
the viewer "Cutover Manager" therefore needs the shared UI_ADMIN_PASSWORD, entered once per
browser session (viewer.viewer_sidebar draws unlock_box() until then). That one unlock
covers both the Cutover Manager's read-only views (e.g. the Status page) and every write
action (time travel, pause, status override, run-now buttons, simulated replies, Resend,
plan import, digest send). can_write() checks the token again (defence in depth).
If UI_ADMIN_PASSWORD is empty, nobody can view as Cutover Manager (safe by default).
v0.23: the Admin viewer (Admin tab) has its OWN password ADMIN_PASSWORD and unlock (end of file).
Leadership stays selectable without a password: a known PoC gap until real sign-in
(Entra ID). The UI is also bound to 127.0.0.1 in docker-compose.

The session keeps only an HMAC of the password, never the password itself; the
comparison is constant-time (hmac.compare_digest).
"""

from __future__ import annotations

import hmac
import time

import streamlit as st
from sqlalchemy.orm import Session

from cutover.config import get_settings
from cutover.db import record_event, utcnow_naive
from cutover.engine import cm_access
from cutover.engine.access import Principal, Role
from cutover.engine.admin_access import ADMIN_VIEWER, AdminActor, admin_configured, check_password, verify_token
from cutover.ui.common import get_engine

SESSION_KEY = "ui_admin"


def unlock_token(password: str) -> str:
    """v0.27: the same HMAC as engine.cm_access.cm_token (the engine re-checks it on every CM write)."""
    return cm_access.cm_token(password)


def actor(principal: Principal | None) -> str:
    """Audit actor for UI actions: who the viewer claimed to be (PoC: no login)."""
    return f"ui:{principal.label}" if principal is not None else "ui"


def _password() -> str:
    return get_settings().ui_admin_password.get_secret_value()


def is_unlocked() -> bool:
    """True if this browser session entered the admin password (and one is configured)."""
    password = _password()
    return bool(password) and hmac.compare_digest(st.session_state.get(SESSION_KEY, ""), unlock_token(password))


def unlock_box() -> None:
    """Sidebar password form for the Cutover Manager viewer. Failed attempts are audited."""
    password = _password()
    if not password:
        st.sidebar.warning("The Cutover Manager view is disabled: UI_ADMIN_PASSWORD is not set.")
        return
    with st.sidebar.form("ui_admin_form", clear_on_submit=True):
        entered = st.text_input("Admin password (Cutover Manager)", type="password")
        if st.form_submit_button("Unlock"):
            if hmac.compare_digest(entered.encode(), password.encode()):
                st.session_state[SESSION_KEY] = unlock_token(password)
                st.rerun()
            time.sleep(1)  # slow down guessing
            with Session(get_engine()) as s, s.begin():
                record_event(s, actor="ui:Cutover Manager", event_type="ui_unlock_failed", sim_utc=utcnow_naive(),
                             entity_type="control", entity_id="ui", reason="wrong admin password")
            st.error("Wrong password.")


def lock_button() -> None:
    """Sidebar 'Lock' for an unlocked session, on every page (drawn by viewer_sidebar)."""
    if st.sidebar.button("Lock (leave Cutover Manager)", key="ui_admin_lock"):
        st.session_state.pop(SESSION_KEY, None)
        st.rerun()
    st.sidebar.caption("🔓 Cutover Manager unlocked for this session.")


def can_write(principal: Principal | None) -> bool:
    """True if this session may run write actions (token checked again: defence in depth)."""
    return principal is not None and principal.role == Role.CUTOVER_MANAGER and is_unlocked()


def cutover_manager_actor() -> cm_access.CutoverManagerActor | None:
    """v0.27: the verified Cutover Manager of this session (viewer Cutover Manager AND UI_ADMIN_PASSWORD
    entered), for the engine writers that call require_cutover_manager(). Never for the Admin viewer."""
    if st.session_state.get("viewer_role") != Role.CUTOVER_MANAGER.value:
        return None
    return cm_access.verify_token(st.session_state.get(SESSION_KEY), get_settings())


def locked_note(what: str) -> None:
    st.caption(f"🔒 {what}: Cutover Manager only (choose that viewer and enter the admin password).")


# --- v0.23 Admin tab: a SEPARATE unlock (ADMIN_PASSWORD, own session key, own HMAC context) ---------------
# Unlocking the Cutover Manager never unlocks Admin and the reverse: different keys, different tokens
# (engine/admin_access.admin_token). Empty ADMIN_PASSWORD = the Admin tab stays locked.

ADMIN_SESSION_KEY = "ui_client_admin"


def admin_actor() -> AdminActor | None:
    """The verified Admin of this session: the viewer chosen is Admin AND the Admin password was entered."""
    if st.session_state.get("viewer_role") != ADMIN_VIEWER:
        return None
    return verify_token(st.session_state.get(ADMIN_SESSION_KEY), get_settings())


def admin_unlock_box() -> None:
    """Sidebar password form for the Admin viewer. Failed attempts are audited (never the attempt)."""
    settings = get_settings()
    if not admin_configured(settings):
        st.sidebar.warning("The Admin tab is disabled: ADMIN_PASSWORD is not set.")
        return
    with st.sidebar.form("ui_client_admin_form", clear_on_submit=True):
        entered = st.text_input("Admin password (Admin tab)", type="password")
        if st.form_submit_button("Unlock Admin"):
            token = check_password(entered, settings)
            if token is not None:
                st.session_state[ADMIN_SESSION_KEY] = token
                st.rerun()
            time.sleep(1)  # slow down guessing
            with Session(get_engine()) as s, s.begin():
                record_event(s, actor="ui:Admin", event_type="admin_unlock_failed", sim_utc=utcnow_naive(),
                             entity_type="control", entity_id="admin", reason="wrong Admin password")
            st.error("Wrong password.")


def admin_lock_button() -> None:
    if st.sidebar.button("Lock (leave Admin)", key="ui_client_admin_lock"):
        st.session_state.pop(ADMIN_SESSION_KEY, None)
        st.rerun()
    st.sidebar.caption("🔓 Admin unlocked for this session.")
