"""'Viewing as' sidebar: who is looking (PoC stand-in for a login).

Phase 10b: the Cutover Manager viewer exists only after the admin password was entered in
this browser session (guard.unlock_box); until then viewer_sidebar() returns None, so no
page can treat the session as the Cutover Manager.

The choice becomes a Principal built and validated in code (engine.access). Pages
pass that Principal to queries and chat tools; nothing the user types into the
chat can change it. The selection is copied to plain session keys so it survives
switching pages (Streamlit drops widget state of widgets a page does not draw).
"""

from __future__ import annotations

import streamlit as st
from sqlalchemy.orm import Session

from cutover.engine.access import AccessError, Principal, Role, known_people, known_streams, make_principal
from cutover.engine.admin_access import ADMIN_VIEWER, AdminActor
from cutover.ui.common import get_engine
from cutover.ui.guard import admin_actor, admin_lock_button, admin_unlock_box, is_unlocked, lock_button, unlock_box

# v0.23: "Admin" is a viewer choice but NOT a plan Role: it gets no Principal, so every data page and the
# chat refuse it; it only opens the Admin tab (require_admin_page).
_ROLES = [r.value for r in Role] + [ADMIN_VIEWER]


def _keep(widget_key: str, store_key: str) -> None:
    st.session_state[store_key] = st.session_state[widget_key]


def _pick(label: str, options: list[str], store_key: str, widget_key: str) -> str | None:
    if not options:
        return None
    current = st.session_state.get(store_key)
    index = options.index(current) if current in options else 0
    value = st.sidebar.selectbox(label, options, index=index, key=widget_key,
                                 on_change=_keep, args=(widget_key, store_key))
    st.session_state[store_key] = value
    return value


def viewer_sidebar() -> Principal | None:
    """Draw the picker; return the validated Principal (None if no valid viewer yet)."""
    with Session(get_engine()) as s:
        people, streams = known_people(s), known_streams(s)
    st.sidebar.subheader("Viewing as")
    role = _pick("Role", _ROLES, "viewer_role", "viewer_role_w")
    email = _pick("Person", people, "viewer_email", "viewer_email_w") if role == Role.ASSIGNEE else None
    stream = _pick("Stream", streams, "viewer_stream", "viewer_stream_w") if role == Role.WORKSTREAM_LEAD else None
    st.sidebar.caption("PoC: pick the viewer here (later: the signed-in user). What each role may see is "
                       "enforced in code; the chatbot cannot change it.")
    if role == ADMIN_VIEWER:  # v0.23: its own password; never a Principal (no task data, no chat)
        if admin_actor() is None:
            admin_unlock_box()
            st.sidebar.info("Enter the Admin password to open the Admin tab.")
        else:
            admin_lock_button()
        return None
    if role == Role.CUTOVER_MANAGER:  # Phase 10b: the role itself needs the password
        if not is_unlocked():
            unlock_box()
            st.sidebar.info("Enter the admin password to view as Cutover Manager.")
            return None
        lock_button()
    try:
        with Session(get_engine()) as s:
            return make_principal(s, role, email=email, stream=stream)
    except AccessError as exc:
        st.sidebar.warning(str(exc))
        return None


def stored_role() -> str | None:
    """The viewer role kept in the session (for the navigation menu only, never for access)."""
    return st.session_state.get("viewer_role")


def require_role(principal: Principal | None, *roles: Role, page: str) -> Principal:
    """THE gate for a restricted page (Phase 10): call right after viewer_sidebar(), before
    loading any data. Hiding the page in the menu (ui/nav.py) is cosmetic; this check is what
    refuses a typed URL or a stale session."""
    if principal is None or principal.role not in roles:
        who = " or the ".join(r.value for r in roles)
        st.error(f"🔒 Access denied: the {page} page is for the {who} only.")
        st.stop()
    return principal


def require_admin_page() -> AdminActor:
    """THE gate for the Admin tab (v0.23): call right after viewer_sidebar(), before reading anything.
    Only a session that chose the Admin viewer AND entered ADMIN_PASSWORD passes; the Cutover Manager
    (even unlocked) and every other role are refused. Engine writes check require_admin() again."""
    admin = admin_actor()
    if admin is None:
        st.error("🔒 Access denied: the Admin page is for the Admin only (choose the Admin viewer and enter "
                 "the Admin password; it stays locked while ADMIN_PASSWORD is not set).")
        st.stop()
    return admin
