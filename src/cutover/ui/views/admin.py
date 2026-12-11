"""Admin tab (v0.23, Client Configurability 1a): client branding, client settings, secret store status,
allow-list upload. v0.26 (1c): the Microsoft connection (IDs, write-only client secret, Test connection).
v0.27 separation of duties: the plan source (file / SharePoint URL, poll interval, Test source, write-back) moved
to the Cutover Manager's Production Cutover page; the Admin sees it here READ-ONLY (one status line + flag).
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
from cutover.engine import ms_connection as mc
from cutover.engine import plan_location as pl
from cutover.engine import plan_writeback as wbk
from cutover.engine.client_settings import SettingError
from cutover.db import utcnow_naive
from cutover.redact import safe_error
from cutover.ui.common import get_engine, local, md_escape, runtime_settings
from cutover.ui.layout import section, tile_row
from cutover.ui.viewer import require_admin_page, viewer_sidebar

PREVIEW_KEY = "admin_allowlist_preview"
FLASH_KEY = "admin_flash"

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

# --- Microsoft connection (v0.26; shared with 1e Graph mail) -------------------------------------------------
msst = mc.ms_status(engine, settings, utcnow_naive().date())
with Session(engine) as s:
    psrc = pl.source_status(s, settings)
with section("Microsoft connection", "The app registration the agent signs in with (SharePoint plan source; later "
             "Graph mail). The client secret is write-only", key="adm_ms", icon=":material/cloud:"):
    if msst.mock:
        st.warning("MOCK Microsoft Graph (MS_GRAPH_MODE=mock, test only): no Microsoft service is contacted; plan "
                   "files are served from MS_MOCK_DIR." + (f" Refused now: {msst.mock_refused}." if msst.mock_refused
                                                          else ""))
    tenant = st.text_input("Tenant ID", value=msst.tenant_id or "", key="adm_ms_tenant",
                           help="Directory (tenant) ID GUID, or the tenant's domain such as contoso.onmicrosoft.com.")
    client_id = st.text_input("Client (application) ID", value=msst.client_id or "", key="adm_ms_client",
                              help="Application (client) ID GUID of the app registration client IT created.")
    if st.button("Save IDs", key="adm_ms_save_ids"):
        try:
            with Session(engine) as s, s.begin():
                for key, value, old in ((cs.MS_TENANT_ID, tenant, msst.tenant_id),
                                        (cs.MS_CLIENT_ID, client_id, msst.client_id)):
                    if value.strip() and value.strip().lower() != (old or ""):
                        mc.set_setting(s, admin, settings, key, value)
            _flash("success", "Microsoft connection IDs saved.")
        except Exception as exc:  # noqa: BLE001
            _fail(exc)
    changed = f" (changed {local(msst.secret_changed_utc)})" if msst.secret_changed_utc else ""
    st.markdown(f"Client secret: **{'set' if msst.secret_set else 'not set'}**{changed}")
    if not msst.secret_store_ok:
        st.warning(msst.secret_store_reason)
    secret = st.text_input("New client secret", type="password", key="adm_ms_secret",
                           help="Write-only: stored encrypted, never shown again, never logged or audited.")
    b1, b2 = st.columns(2)
    if b1.button("Save secret", key="adm_ms_save_secret", disabled=not secret or not msst.secret_store_ok):
        try:
            mc.set_secret(engine, admin, settings, secret)
            del st.session_state["adm_ms_secret"]
            _flash("success", "Client secret saved (encrypted).")
        except Exception as exc:  # noqa: BLE001
            st.error(f"Not saved: {safe_error(exc, secrets=(secret,))}")
    if b2.button("Remove secret", key="adm_ms_clear_secret", disabled=not msst.secret_set):
        mc.clear_secret(engine, admin, settings)
        _flash("success", "Client secret removed.")
    exp = st.date_input("Client secret expires on (optional)", value=msst.expires, key="adm_ms_expires",
                        format="YYYY-MM-DD", help="From the app registration. Status and Admin warn 30 days ahead.")
    e1, e2 = st.columns(2)
    if e1.button("Save expiry date", key="adm_ms_save_exp", disabled=exp is None or exp == msst.expires):
        try:
            with Session(engine) as s, s.begin():
                mc.set_setting(s, admin, settings, cs.MS_SECRET_EXPIRES, exp.isoformat())
            _flash("success", "Expiry date saved.")
        except Exception as exc:  # noqa: BLE001
            _fail(exc)
    if e2.button("Clear expiry date", key="adm_ms_clear_exp", disabled=msst.expires is None):
        with Session(engine) as s, s.begin():
            mc.clear_setting(s, admin, settings, cs.MS_SECRET_EXPIRES)
        _flash("success", "Expiry date cleared.")
    if msst.expiry_warning:
        st.warning(msst.expiry_warning)
    if st.button("Test connection", key="adm_ms_test",
                 help="Signs in and makes one harmless read (the SharePoint site, when a location is set)."):
        ok_, words = mc.check_connection(engine, admin, settings, file_url=psrc.url)
        (st.success if ok_ else st.error)(md_escape(words))


# --- plan source: READ-ONLY for the Admin (v0.27; the controls are on the Cutover Manager's Production Cutover page)
with Session(engine) as s:
    ext = wbk.external_change(s)
with section("Plan source (read-only)", "Source, location in force, last read, result, external-change flag. "
             "Changed by the Cutover Manager only", key="adm_plan_ro", icon=":material/description:"):
    (st.caption if psrc.ok is not False else st.warning)(md_escape(pl.status_line(psrc, local)))
    flag = ext is not None and not ext.acknowledged
    st.markdown(f"External change not yet acknowledged: **{'yes' if flag else 'no'}**"
                + (" (DURING the cutover)" if flag and ext.in_progress else ""))
    st.caption("Separation of duties: the plan source, the poll interval and write-back are set by the Cutover "
               "Manager on the Production Cutover page. Use Test connection above to check Microsoft access.")

# --- client settings -------------------------------------------------------------------------------------
with Session(engine) as s:
    rows = cs.rows(s, settings)
with section("Client settings", "Every client setting (read-only table). Admin: branding, Microsoft connection; "
             "Cutover Manager: plan.* keys. The database value wins over .env, which wins over the safe default", key="adm_settings", count=len(rows),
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
