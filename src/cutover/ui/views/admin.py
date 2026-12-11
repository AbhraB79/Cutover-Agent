"""Admin tab (v0.23, Client Configurability 1a): client branding, client settings, secret store status,
allow-list upload. v0.24 (1b): the plan source (which plan file the agent reads; Test source is read-only).
v0.26 (1c): the Microsoft connection (IDs, write-only client secret, Test connection) and the SharePoint source
(URL, poll interval, Test source, write-back switch with a typed confirmation).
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


def _render_probe(probe: pl.SourceTest) -> None:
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


# --- plan source (v0.24; v0.26 SharePoint) ---------------------------------------------------------------
with Session(engine) as s:
    plan_has_tasks = pl.has_active_tasks(s)
    poll_now = pl.poll_seconds(s, settings)
    wbst = wbk.writeback_status(s, settings)
    ext = wbk.external_change(s)
plan_files = pl.candidate_files(settings)
SP_LABEL = "SharePoint (MOCK)" if settings.ms_graph_mode == "mock" else "SharePoint"
TYPE_LABELS = {"local": pl.SOURCE_LABELS["local"], "sharepoint": SP_LABEL}
with section("Plan source", "Where the agent reads the cutover plan: source type, file in force, last read",
             key="adm_plan", icon=":material/description:"):
    choice = st.radio("Source type", list(TYPE_LABELS.values()), horizontal=True, key="adm_plan_type",
                      index=list(TYPE_LABELS).index(psrc.source_type),
                      help="Local file: an .xlsx in the plan folder. SharePoint: the client's controlled plan, "
                           "read through Microsoft Graph.")
    chosen = next(k for k, v in TYPE_LABELS.items() if v == choice)
    if psrc.source_type == "sharepoint":
        st.markdown(f"In force: **{SP_LABEL}** file **{md_escape(psrc.name)}**"
                    + (f" (`{md_escape(psrc.url)}`)" if psrc.url else "") + ".")
    else:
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
        if psrc.etag:
            st.caption(f"eTag: {md_escape(psrc.etag)} · version marker: {md_escape(psrc.version or '')}")
        elif psrc.version:
            st.caption(f"Version marker: {psrc.version}")
    if ext is not None and not ext.acknowledged:
        (st.error if ext.in_progress else st.warning)(
            f"The SharePoint plan was changed outside the agent ({local(ext.at)}, last modified by "
            f"{md_escape(ext.modified_by or 'unknown')}"
            + (", DURING the cutover" if ext.in_progress else "") + "). It was imported; the Cutover Manager "
            "acknowledges this on the Status page.")

    if chosen == "local":
        if psrc.source_type == "sharepoint":
            st.info("Switching back to a local plan file: pick the file, test it, then press Switch to local file.")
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
                _render_probe(probe)
            with Session(engine) as s:
                change_needs_word = pl.needs_confirmation(s, settings, pl.plan_folder(settings) / pick)
            word = ""
            if change_needs_word or (plan_has_tasks and psrc.origin == pl.ORIGIN_ADMIN):
                st.warning("Tasks exist. Changing the plan file re-imports from the new file on the next agent run: "
                           "tasks that are not in it are marked removed (kept for audit). Use Test source first.")
                word = st.text_input(f"Type {pl.CONFIRM_WORD} to confirm a change of plan file", key="adm_plan_word")
            c1, c2 = st.columns(2)
            if psrc.source_type == "sharepoint":
                if c1.button("Switch to local file", key="adm_plan_to_local", type="primary"):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.set_location(s, admin, settings, pick, confirm=word)
                            pl.set_source(s, admin, settings, "local", confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", f"Plan source set to the local file {pick}.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
            else:
                if c1.button("Save plan file", key="adm_plan_save", type="primary", disabled=pick == psrc.name
                             and psrc.origin == pl.ORIGIN_ADMIN):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.set_location(s, admin, settings, pick, confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", f"Plan file set to {pick}. The agent reads it on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
                if c2.button("Use .env PLAN_PATH again", key="adm_plan_clear",
                             disabled=psrc.origin != pl.ORIGIN_ADMIN):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.clear_location(s, admin, settings, confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", "PLAN_PATH from .env is in force again. The agent reads it on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
    else:
        url = st.text_input("SharePoint file URL", value=psrc.url or "", key="adm_sp_url", max_chars=400,
                            help="The file's direct URL: https://<tenant>.sharepoint.com/sites/<site>/<library>/"
                                 "<folder>/<file>.xlsx (not a sharing link).")
        poll = st.number_input("Poll interval (seconds)", min_value=cs.POLL_MIN, max_value=cs.POLL_MAX,
                               value=poll_now, step=10, key="adm_sp_poll",
                               help="How often the agent checks the file's version. Unchanged files are not "
                                    "downloaded.")
        if st.button("Test source", key="adm_sp_test", disabled=not url.strip(),
                     help="Downloads the file once and runs every import rule. Nothing is imported or changed."):
            with Session(engine) as s:
                st.session_state[PLAN_TEST_KEY] = ("sp", url.strip(), pl.probe_sharepoint(s, admin, settings, url))
        held = st.session_state.get(PLAN_TEST_KEY)
        if isinstance(held, tuple) and held[0] == "sp" and held[1] == url.strip():
            _render_probe(held[2])
        source_changes = psrc.source_type != "sharepoint" or url.strip() != (psrc.url or "")
        word = ""
        if plan_has_tasks and source_changes:
            st.warning("Tasks exist. Changing the plan source re-imports from the new source on the next agent run: "
                       "tasks that are not in it are marked removed (kept for audit). Use Test source first.")
            word = st.text_input(f"Type {pl.CONFIRM_WORD} to confirm a change of plan source", key="adm_sp_word")
        if st.button("Save SharePoint source", key="adm_sp_save", type="primary",
                     disabled=not url.strip() or (not source_changes and int(poll) == poll_now)):
            try:
                with Session(engine) as s, s.begin():
                    if source_changes:
                        pl.set_source(s, admin, settings, "sharepoint", url=url, confirm=word)
                    if int(poll) != poll_now:
                        pl.set_poll_seconds(s, admin, settings, str(int(poll)))
                st.session_state.pop(PLAN_TEST_KEY, None)
                _flash("success", "SharePoint plan source saved. The agent reads it on its next poll.")
            except Exception as exc:  # noqa: BLE001
                _fail(exc)
        if psrc.source_type == "sharepoint":
            st.markdown("**Write-back to SharePoint** (Status, % Complete and Comments only)")
            st.caption(f"Now: **{'on' if wbst['enabled'] else 'off'}** · mechanism {wbst['mode']} "
                       "(PLAN_WRITEBACK_MODE) · when off, status changes stay in the database and the audit log.")
            if wbst["error"]:
                st.warning(f"Last write-back problem: {md_escape(wbst['error'])}. The database keeps every status.")
            if wbst["enabled"]:
                if st.button("Turn write-back off", key="adm_wb_off"):
                    with Session(engine) as s, s.begin():
                        wbk.set_writeback(s, admin, settings, False)
                    _flash("success", "Write-back turned off.")
            else:
                wb_word = st.text_input(f"Type {wbk.ENABLE_WORD} to let the agent write to the SharePoint plan",
                                        key="adm_wb_word")
                if st.button("Turn write-back on", key="adm_wb_on", disabled=not wb_word):
                    try:
                        with Session(engine) as s, s.begin():
                            wbk.set_writeback(s, admin, settings, True, confirm=wb_word)
                        _flash("success", "Write-back turned on: the agent writes on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)

# --- client settings -------------------------------------------------------------------------------------
with Session(engine) as s:
    rows = cs.rows(s, settings)
with section("Client settings", "What the Admin may change (branding, plan source, Microsoft connection); the database "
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
