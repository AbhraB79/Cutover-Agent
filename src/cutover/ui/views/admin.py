"""Admin tab (v0.23, Client Configurability 1a): client branding, client settings, secret store status,
allow-list upload. v0.24 (1b): the plan source (which plan file the agent reads; Test source is read-only).
Admin viewer only: separate ADMIN_PASSWORD; the Cutover Manager cannot open it.

Access: viewer.require_admin_page() before anything is read; every engine write calls require_admin()
again (server side). Nothing here talks to an outside service. Uploaded files are untrusted data: the
logo is re-encoded (engine/branding.py), the allow-list workbook is only read, never evaluated
(engine/allowlist.py), and nothing changes until the Admin confirms the preview.
"""

from __future__ import annotations

import hashlib

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters import secret_store
from cutover.adapters.file_store import make_file_store
from cutover.engine import allowlist as al
from cutover.engine import branding
from cutover.engine import client_settings as cs
from cutover.engine import plan_location as pl
from cutover.engine.client_settings import SettingError
from cutover.redact import safe_error
from cutover.ui.common import get_engine, local, md_escape, runtime_settings
from cutover.ui.layout import section, tile_row
from cutover.ui.viewer import require_admin_page, viewer_sidebar

PREVIEW_KEY = "admin_allowlist_preview"
FLASH_KEY = "admin_flash"
PLAN_TEST_KEY = "admin_plan_test"

st.title("Admin")
viewer_sidebar()
admin = require_admin_page()  # before ANY data is read
settings = runtime_settings()
engine = get_engine()
store = make_file_store(settings)
st.caption("Client configuration for this deployment. Only the Admin sees this tab; every change is "
           "recorded in the audit log. Safety settings (DRY_RUN, mail provider, caps, gates) are not "
           "editable here.")


def _flash(kind: str, msg: str) -> None:
    st.session_state[FLASH_KEY] = (kind, msg)
    st.rerun()


def _fail(exc: Exception) -> None:
    known = (SettingError, branding.LogoError, al.AllowlistError, ValueError)
    st.error(str(exc) if isinstance(exc, known) else f"Failed: {safe_error(exc)}")


if FLASH_KEY in st.session_state:
    kind, msg = st.session_state.pop(FLASH_KEY)
    getattr(st, kind)(msg)

# --- branding --------------------------------------------------------------------------------------------
with Session(engine) as s:
    name, logo = branding.current(s, settings, store)
with section("Branding", "Optional client name and logo, shown on every page for every role",
             key="adm_branding", icon=":material/palette:"):
    st.markdown("**Client name**")
    new_name = st.text_input("Client name", value=name or "", max_chars=cs.NAME_MAX, key="adm_name",
                             label_visibility="collapsed", help=f"Plain text, at most {cs.NAME_MAX} characters.")
    c1, c2 = st.columns(2)
    if c1.button("Save name", key="adm_name_save"):
        try:
            branding.set_name(engine, admin, settings, new_name)
            _flash("success", "Client name saved.")
        except Exception as exc:  # noqa: BLE001
            _fail(exc)
    if c2.button("Remove name", key="adm_name_remove", disabled=name is None):
        branding.remove_name(engine, admin, settings)
        _flash("success", "Client name removed.")

    st.markdown("**Client logo**")
    if logo:
        st.image(logo, width=160)
    else:
        st.caption("No logo set.")
    up = st.file_uploader("Logo (PNG or JPG)", type=["png", "jpg", "jpeg"], key="adm_logo_file", max_upload_size=1,
                          help=f"At most {branding.LOGO_MAX_BYTES // 1024} KB and {branding.LOGO_MAX_INPUT_PX} px "
                               f"per side. Checked by content (no SVG), re-encoded as PNG without metadata, "
                               f"shown at most {branding.LOGO_MAX_OUTPUT_PX} px.")
    c3, c4 = st.columns(2)
    if c3.button("Save logo", key="adm_logo_save", disabled=up is None):
        try:
            branding.set_logo(engine, admin, settings, store, up.getvalue())
            _flash("success", "Logo saved.")
        except Exception as exc:  # noqa: BLE001
            _fail(exc)
    if c4.button("Remove logo", key="adm_logo_remove", disabled=logo is None):
        branding.remove_logo(engine, admin, settings, store)
        _flash("success", "Logo removed.")

# --- plan source (v0.24) ---------------------------------------------------------------------------------
with Session(engine) as s:
    psrc = pl.source_status(s, settings)
    plan_has_tasks = pl.has_active_tasks(s)
plan_files = pl.candidate_files(settings)
with section("Plan source", "Where the agent reads the cutover plan: source type, file in force, last read",
             key="adm_plan", icon=":material/description:"):
    st.radio("Source type", [pl.SOURCE_LABELS["local"], "SharePoint (available in a later phase)"], index=0,
             disabled=True, horizontal=True, key="adm_plan_type",
             help="Only a local plan file is available in this phase.")
    st.markdown(f"In force: **{md_escape(psrc.name)}** from **{pl.ORIGIN_LABELS[psrc.origin]}** "
                f"(plan folder `{pl.plan_folder(settings)}`).")
    if psrc.last_at is None:
        st.caption("The agent has not read the plan yet.")
    else:
        with tile_row("adm_plan_tiles", long_values=True):
            st.metric("Last read by the agent", local(psrc.last_at))
            st.metric("Result", "ok" if psrc.ok else "error")
            st.metric("Tasks found", "-" if psrc.tasks is None else psrc.tasks)
            st.metric("Size", "-" if psrc.size is None else f"{psrc.size:,} bytes")
        if not psrc.ok:
            st.error(f"Last read failed: {md_escape(psrc.error or 'unknown error')}. The previous plan stays in force.")
        if psrc.version:
            st.caption(f"Version marker: {psrc.version}")

    if not plan_files:
        st.warning("No .xlsx file found in the plan folder.")
    else:
        pick = st.selectbox("Plan file (in the plan folder)", plan_files, key="adm_plan_pick",
                            index=plan_files.index(psrc.name) if psrc.name in plan_files else 0,
                            help="Only .xlsx files directly in the plan folder can be chosen.")
        if st.button("Test source", key="adm_plan_test",
                     help="Reads the file and runs every import rule. Nothing is imported or changed."):
            with Session(engine) as s:
                st.session_state[PLAN_TEST_KEY] = pl.probe_location(s, admin, settings, pick)
        probe: pl.SourceTest | None = st.session_state.get(PLAN_TEST_KEY)
        if probe is not None and probe.name == pick:
            st.markdown(f"**Test of {md_escape(probe.name)}** (nothing has changed)")
            if probe.ok:
                st.success("Readable, expected headers found.")
                with tile_row("adm_plan_test_tiles"):
                    st.metric("Tasks found", probe.tasks)
                    st.metric("Would be added", probe.would_add)
                    st.metric("Would be marked removed", probe.would_remove)
            else:
                st.error(f"Not usable: {md_escape(probe.error or 'unknown error')}")
                if probe.missing_headers:
                    st.caption("Missing headers: " + ", ".join(probe.missing_headers))
        with Session(engine) as s:
            change_needs_word = pl.needs_confirmation(s, settings, pl.plan_folder(settings) / pick)
        word = ""
        if change_needs_word or (plan_has_tasks and psrc.origin == pl.ORIGIN_ADMIN):
            st.warning("Tasks exist. Changing the plan file re-imports from the new file on the next agent run: "
                       "tasks that are not in it are marked removed (kept for audit). Use Test source first.")
            word = st.text_input(f"Type {pl.CONFIRM_WORD} to confirm a change of plan file", key="adm_plan_word")
        c1, c2 = st.columns(2)
        if c1.button("Save plan file", key="adm_plan_save", type="primary", disabled=pick == psrc.name
                     and psrc.origin == pl.ORIGIN_ADMIN):
            try:
                with Session(engine) as s, s.begin():
                    pl.set_location(s, admin, settings, pick, confirm=word)
                st.session_state.pop(PLAN_TEST_KEY, None)
                _flash("success", f"Plan file set to {pick}. The agent reads it on its next run.")
            except Exception as exc:  # noqa: BLE001
                _fail(exc)
        if c2.button("Use .env PLAN_PATH again", key="adm_plan_clear", disabled=psrc.origin != pl.ORIGIN_ADMIN):
            try:
                with Session(engine) as s, s.begin():
                    pl.clear_location(s, admin, settings, confirm=word)
                st.session_state.pop(PLAN_TEST_KEY, None)
                _flash("success", "PLAN_PATH from .env is in force again. The agent reads it on its next run.")
            except Exception as exc:  # noqa: BLE001
                _fail(exc)

# --- client settings -------------------------------------------------------------------------------------
with Session(engine) as s:
    rows = cs.rows(s, settings)
with section("Client settings", "What the Admin may change in this phase (branding, plan source); the database "
             "value wins over .env, which wins over the safe default", key="adm_settings", count=len(rows),
             icon=":material/tune:"):
    st.dataframe(pd.DataFrame({
        "Setting": [r.label for r in rows],
        "Key": [r.key for r in rows],
        "Value": [("set" if r.key == cs.BRANDING_LOGO and r.value else (r.value or "(not set)")) for r in rows],
        "Changed by": [r.updated_by or "" for r in rows],
        "Changed at": [local(r.updated_utc) for r in rows],
    }), hide_index=True, width="stretch")

# --- secrets (status only) -------------------------------------------------------------------------------
sstore = secret_store.make_secret_store(engine, settings)
ok, why = sstore.available()
names = sorted(secret_store.SECRET_NAMES)
with section("Secrets", "Encrypted client secrets: write-only, shown only as set / not set",
             key="adm_secrets", count=len(names), icon=":material/key:"):
    (st.success if ok else st.warning)(why)
    if not names:
        st.caption("No secrets are used yet. Later phases (SharePoint, Microsoft Graph mail) add theirs here.")
    else:
        stats = [sstore.status(n) for n in names]
        st.dataframe(pd.DataFrame({
            "Secret": [x.name for x in stats], "Status": ["set" if x.is_set else "not set" for x in stats],
            "Changed at": [local(x.updated_utc) for x in stats], "Changed by": [x.updated_by or "" for x in stats],
        }), hide_index=True, width="stretch")

# --- allow-list ------------------------------------------------------------------------------------------
with Session(engine) as s:
    eff = al.effective_allowlist(s, settings)
    hist = al.history(s)
with section("Allow-list", "Who may be emailed and whose replies are read; roles still come from the plan",
             key="adm_allowlist", count=len(eff.emails), icon=":material/verified_user:"):
    if eff.source == al.SOURCE_ADMIN:
        st.markdown(f"In force: **Admin upload** of {local(eff.uploaded_utc)}, {len(eff.emails)} address(es).")
    else:
        st.markdown(f"In force: **ALLOWLIST_EMAILS from .env**, {len(eff.emails)} address(es).")
    st.caption("An upload REPLACES the whole list. An empty list sends nothing. Assignees not on the list are "
               "not emailed (their notification is skipped); once an address is added, its skipped "
               "notifications go out on a later agent run, subject to DRY_RUN and the global pause.")
    st.download_button("Download template", data=al.template_xlsx(), file_name="allowlist_template.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       key="adm_al_template")
    f = st.file_uploader("Allow-list workbook (.xlsx)", type=["xlsx"], key="adm_al_file", max_upload_size=2,
                         help="First sheet; a column headed " + ", ".join(al.HEADERS) + " (any letter case). "
                              f"At most {al.MAX_ADDRESSES} addresses and "
                              f"{al.MAX_UPLOAD_BYTES // (1024 * 1024)} MB. Formulas are not accepted.")
    if f is not None and st.button("Preview", key="adm_al_preview_btn"):
        parsed = al.parse_upload(f.getvalue(), f.name)
        with Session(engine) as s:
            st.session_state[PREVIEW_KEY] = al.build_preview(s, settings, parsed)

    preview: al.Preview | None = st.session_state.get(PREVIEW_KEY)
    if preview is not None and (f is None or hashlib.sha256(f.getvalue()).hexdigest() != preview.parsed.sha256):
        st.session_state.pop(PREVIEW_KEY, None)  # the file changed or was removed: never apply a stale preview
        preview = None
    if preview is not None:
        p = preview.parsed
        st.markdown("**Preview** (nothing has changed yet)")
        with tile_row("adm_al_tiles"):
            for label, value in (("Rows read", p.rows_read), ("Valid", len(p.valid)), ("Invalid", len(p.invalid)),
                                 ("Duplicates", p.duplicates), ("Would be added", len(preview.added)),
                                 ("Would be removed", len(preview.removed))):
                st.metric(label, value)
        if p.error:
            st.error(f"Refused: {p.error}.")
        if p.invalid:
            st.markdown("Invalid rows")
            st.dataframe(pd.DataFrame({"Row": [i.row for i in p.invalid], "Value": [i.value for i in p.invalid],
                                       "Reason": [i.reason for i in p.invalid]}), hide_index=True, width="stretch")
        if preview.added:
            st.markdown("Would be added")
            st.dataframe(pd.DataFrame({"Email": list(preview.added)}), hide_index=True, width="stretch")
        if preview.removed:
            st.markdown("Would be removed")
            st.dataframe(pd.DataFrame({"Email": list(preview.removed)}), hide_index=True, width="stretch")
        if preview.people_missing:
            st.warning(f"{len(preview.people_missing)} plan assignee(s) / People sheet address(es) are not on the "
                       "new list: they will not be emailed and their replies will be ignored.")
            st.dataframe(pd.DataFrame({"Not on the new list": list(preview.people_missing)}),
                         hide_index=True, width="stretch")
        ack = True
        if preview.cutover_manager_missing:
            st.warning("The Cutover Manager's address (CUTOVER_MANAGER_EMAIL) is NOT on the new list: escalations "
                       "and blocked / unclear-reply emails to the Cutover Manager will not be sent.")
            ack = st.checkbox("I understand: the Cutover Manager will not receive escalation emails",
                              key="adm_al_ack")
        b1, b2 = st.columns(2)
        if b1.button("Confirm and replace the list", key="adm_al_confirm", type="primary",
                     disabled=not (preview.can_apply and ack)):
            try:
                with Session(engine) as s, s.begin():
                    up_row = al.apply_upload(s, admin, settings, preview, acknowledged_cm_missing=ack)
                    total = up_row.total_after
                st.session_state.pop(PREVIEW_KEY, None)
                _flash("success", f"Allow-list replaced: {total} address(es) in force.")
            except Exception as exc:  # noqa: BLE001
                _fail(exc)
        if b2.button("Discard preview", key="adm_al_discard"):
            st.session_state.pop(PREVIEW_KEY, None)
            st.rerun()

    st.divider()
    if st.button("Revert to .env list", key="adm_al_revert", disabled=eff.source != al.SOURCE_ADMIN,
                 help="Use ALLOWLIST_EMAILS from .env again (the uploaded list is removed; audited)."):
        with Session(engine) as s, s.begin():
            al.revert_to_env(s, admin, settings)
        st.session_state.pop(PREVIEW_KEY, None)
        _flash("success", "Reverted: ALLOWLIST_EMAILS from .env is in force again.")

    st.markdown("**Upload history**")
    if not hist:
        st.caption("No upload yet.")
    else:
        st.dataframe(pd.DataFrame({
            "When": [local(h.uploaded_utc) for h in hist], "By": [h.uploaded_by for h in hist],
            "Action": ["Upload (replace)" if h.action == al.ACTION_REPLACE else "Revert to .env" for h in hist],
            "Rows read": [h.rows_read for h in hist], "Valid": [h.valid_count for h in hist],
            "Invalid": [h.invalid_count for h in hist], "Duplicates": [h.duplicate_count for h in hist],
            "Added": [h.added_count for h in hist], "Removed": [h.removed_count for h in hist],
            "Total after": [h.total_after for h in hist],
        }), hide_index=True, width="stretch")
