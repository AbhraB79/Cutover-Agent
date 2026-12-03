"""Who may press a write button in the PoC UI (Phase 9, H1).

The PoC has no login: "Viewing as" is a picker, so on its own it protects nothing. Every
write action (time travel, pause, status override, run-now buttons, simulated replies,
Resend, plan import, digest send) therefore needs BOTH:
  1. the viewer "Cutover Manager", and
  2. the shared UI_ADMIN_PASSWORD, entered once per browser session.
If UI_ADMIN_PASSWORD is empty, write actions are disabled (safe by default). The UI is
also bound to 127.0.0.1 in docker-compose. Real sign-in (Entra ID) replaces this on Azure.

The session keeps only an HMAC of the password, never the password itself; the
comparison is constant-time (hmac.compare_digest).
"""

from __future__ import annotations

import hashlib
import hmac
import time

import streamlit as st
from sqlalchemy.orm import Session

from cutover.config import get_settings
from cutover.db import record_event, utcnow_naive
from cutover.engine.access import Principal, Role
from cutover.ui.common import get_engine

SESSION_KEY = "ui_admin"


def unlock_token(password: str) -> str:
    return hmac.new(password.encode(), b"cutover-ui-admin", hashlib.sha256).hexdigest()


def actor(principal: Principal | None) -> str:
    """Audit actor for UI actions: who the viewer claimed to be (PoC: no login)."""
    return f"ui:{principal.label}" if principal is not None else "ui"


def can_write(principal: Principal | None) -> bool:
    """True if this session may run write actions. Draws the unlock box in the sidebar."""
    if principal is None or principal.role != Role.CUTOVER_MANAGER:
        return False
    password = get_settings().ui_admin_password.get_secret_value()
    if not password:
        st.sidebar.warning("Write actions are disabled: UI_ADMIN_PASSWORD is not set.")
        return False
    token = unlock_token(password)
    if hmac.compare_digest(st.session_state.get(SESSION_KEY, ""), token):
        if st.sidebar.button("Lock write actions", key="ui_admin_lock"):
            st.session_state.pop(SESSION_KEY, None)
            st.rerun()
        st.sidebar.caption("🔓 Cutover Manager actions unlocked for this session.")
        return True
    with st.sidebar.form("ui_admin_form", clear_on_submit=True):
        entered = st.text_input("Admin password (for write actions)", type="password")
        if st.form_submit_button("Unlock"):
            if hmac.compare_digest(entered.encode(), password.encode()):
                st.session_state[SESSION_KEY] = token
                st.rerun()
            time.sleep(1)  # slow down guessing
            with Session(get_engine()) as s, s.begin():
                record_event(s, actor=actor(principal), event_type="ui_unlock_failed", sim_utc=utcnow_naive(),
                             entity_type="control", entity_id="ui", reason="wrong admin password")
            st.error("Wrong password.")
    return False


def locked_note(what: str) -> None:
    st.caption(f"🔒 {what}: Cutover Manager only (choose that viewer and unlock with the admin password).")
