"""Production Cutover page (v0.27): where the Cutover Manager points the agent at the plan and runs it.

Separation of duties: these controls moved here from the Admin tab. The Admin (client IT) keeps the Microsoft
connection, branding, allow-list and secrets and sees only a read-only plan-source line; the Cutover Manager
cannot open the Admin tab. Moved unchanged in behaviour: source type, local file / SharePoint URL, poll interval,
Test source (read-only), the typed CHANGE PLAN on a source switch, the write-back switch (typed ENABLE WRITEBACK),
the plan status, and the external-change warning with its Acknowledge (before: on the Status page).

Access: viewer.require_role(Cutover Manager) before anything is read, then guard.cutover_manager_actor(); every
engine write calls require_cutover_manager() again (server side, tests/test_admin_access.py CM_WRITERS).
"""

from __future__ import annotations

import streamlit as st
from sqlalchemy.orm import Session

from cutover.clock import SimulatedClock
from cutover.engine import client_settings as cs
from cutover.engine import plan_location as pl
from cutover.engine import plan_writeback as wbk
from cutover.engine.access import Role
from cutover.engine.client_settings import SettingError
from cutover.redact import safe_error
from cutover.ui.common import get_engine, local, md_escape, runtime_settings
from cutover.ui.guard import cutover_manager_actor
from cutover.ui.layout import section, tile_row
from cutover.ui.viewer import require_role, viewer_sidebar

FLASH_KEY = "pc_flash"
PLAN_TEST_KEY = "production_cutover_plan_probe"  # never equal to a widget key

st.title("Production Cutover")
require_role(viewer_sidebar(), Role.CUTOVER_MANAGER, page="Production Cutover")  # before ANY data is read
cm = cutover_manager_actor()
if cm is None:  # defence in depth: the Cutover Manager viewer always comes with the unlock
    st.error("🔒 Access denied: the Production Cutover page needs the unlocked Cutover Manager.")
    st.stop()
settings = runtime_settings()
engine = get_engine()
st.caption("Where the agent reads the cutover plan and whether it writes status back. Only the Cutover Manager "
           "sees this page; every change is recorded in the audit log.")


def _flash(kind: str, msg: str) -> None:
    st.session_state[FLASH_KEY] = (kind, msg)
    st.rerun()


def _fail(exc: Exception) -> None:
    known = (SettingError, ValueError)
    st.error(str(exc) if isinstance(exc, known) else f"Failed: {safe_error(exc)}")


if FLASH_KEY in st.session_state:
    kind, msg = st.session_state.pop(FLASH_KEY)
    getattr(st, kind)(msg)

with Session(engine) as s:
    psrc = pl.source_status(s, settings)

# --- external change of the SharePoint plan (moved from the Status page; kept until acknowledged) -----------
with Session(engine) as s:
    ext = wbk.external_change(s)
if ext is not None and not ext.acknowledged:
    (st.error if ext.in_progress else st.warning)(
        f"The SharePoint plan was changed OUTSIDE the agent ({local(ext.at)}; last modified by "
        f"{md_escape(ext.modified_by or 'unknown')}; eTag {md_escape(ext.old_etag or '-')} → "
        f"{md_escape(ext.new_etag or '-')})" + (" DURING the cutover" if ext.in_progress else "")
        + ". It was imported with the normal rules; check the Audit log (plan_changed_externally).")
    if st.button("Acknowledge", key="pc_ack_external", help="Recorded in the audit log."):
        wbk.acknowledge_external_change(engine, cm, settings, clock=SimulatedClock(engine, settings.tz))
        st.rerun()


def _render_probe(probe: pl.SourceTest) -> None:
    st.markdown(f"**Test of {md_escape(probe.name)}** (nothing has changed)")
    if probe.ok:
        st.success("Readable, expected headers found.")
        with tile_row("pc_plan_test_tiles"):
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
             key="pc_plan", icon=":material/description:"):
    choice = st.radio("Source type", list(TYPE_LABELS.values()), horizontal=True, key="pc_plan_type",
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
        with tile_row("pc_plan_tiles", long_values=True):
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

    if chosen == "local":
        if psrc.source_type == "sharepoint":
            st.info("Switching back to a local plan file: pick the file, test it, then press Switch to local file.")
        if not plan_files:
            st.warning("No .xlsx file found in the plan folder.")
        else:
            pick = st.selectbox("Plan file (in the plan folder)", plan_files, key="pc_plan_pick",
                                index=plan_files.index(psrc.name) if psrc.name in plan_files else 0,
                                help="Only .xlsx files directly in the plan folder can be chosen.")
            if st.button("Test source", key="pc_plan_test",
                         help="Reads the file and runs every import rule. Nothing is imported or changed."):
                with Session(engine) as s:
                    st.session_state[PLAN_TEST_KEY] = pl.probe_location(s, cm, settings, pick)
            probe: pl.SourceTest | None = st.session_state.get(PLAN_TEST_KEY)
            if probe is not None and probe.name == pick:
                _render_probe(probe)
            with Session(engine) as s:
                change_needs_word = pl.needs_confirmation(s, settings, pl.plan_folder(settings) / pick)
            word = ""
            if change_needs_word or (plan_has_tasks and psrc.origin == pl.ORIGIN_ADMIN):
                st.warning("Tasks exist. Changing the plan file re-imports from the new file on the next agent run: "
                           "tasks that are not in it are marked removed (kept for audit). Use Test source first.")
                word = st.text_input(f"Type {pl.CONFIRM_WORD} to confirm a change of plan file", key="pc_plan_word")
            c1, c2 = st.columns(2)
            if psrc.source_type == "sharepoint":
                if c1.button("Switch to local file", key="pc_plan_to_local", type="primary"):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.set_location(s, cm, settings, pick, confirm=word)
                            pl.set_source(s, cm, settings, "local", confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", f"Plan source set to the local file {pick}.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
            else:
                if c1.button("Save plan file", key="pc_plan_save", type="primary", disabled=pick == psrc.name
                             and psrc.origin == pl.ORIGIN_ADMIN):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.set_location(s, cm, settings, pick, confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", f"Plan file set to {pick}. The agent reads it on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
                if c2.button("Use .env PLAN_PATH again", key="pc_plan_clear",
                             disabled=psrc.origin != pl.ORIGIN_ADMIN):
                    try:
                        with Session(engine) as s, s.begin():
                            pl.clear_location(s, cm, settings, confirm=word)
                        st.session_state.pop(PLAN_TEST_KEY, None)
                        _flash("success", "PLAN_PATH from .env is in force again. The agent reads it on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
    else:
        url = st.text_input("SharePoint file URL", value=psrc.url or "", key="pc_sp_url", max_chars=400,
                            help="The file's direct URL: https://<tenant>.sharepoint.com/sites/<site>/<library>/"
                                 "<folder>/<file>.xlsx (not a sharing link).")
        poll = st.number_input("Poll interval (seconds)", min_value=cs.POLL_MIN, max_value=cs.POLL_MAX,
                               value=poll_now, step=10, key="pc_sp_poll",
                               help="How often the agent checks the file's version. Unchanged files are not "
                                    "downloaded.")
        if st.button("Test source", key="pc_sp_test", disabled=not url.strip(),
                     help="Downloads the file once and runs every import rule. Nothing is imported or changed."):
            with Session(engine) as s:
                st.session_state[PLAN_TEST_KEY] = ("sp", url.strip(), pl.probe_sharepoint(s, cm, settings, url))
        held = st.session_state.get(PLAN_TEST_KEY)
        if isinstance(held, tuple) and held[0] == "sp" and held[1] == url.strip():
            _render_probe(held[2])
        source_changes = psrc.source_type != "sharepoint" or url.strip() != (psrc.url or "")
        word = ""
        if plan_has_tasks and source_changes:
            st.warning("Tasks exist. Changing the plan source re-imports from the new source on the next agent run: "
                       "tasks that are not in it are marked removed (kept for audit). Use Test source first.")
            word = st.text_input(f"Type {pl.CONFIRM_WORD} to confirm a change of plan source", key="pc_sp_word")
        if st.button("Save SharePoint source", key="pc_sp_save", type="primary",
                     disabled=not url.strip() or (not source_changes and int(poll) == poll_now)):
            try:
                with Session(engine) as s, s.begin():
                    if source_changes:
                        pl.set_source(s, cm, settings, "sharepoint", url=url, confirm=word)
                    if int(poll) != poll_now:
                        pl.set_poll_seconds(s, cm, settings, str(int(poll)))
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
                if st.button("Turn write-back off", key="pc_wb_off"):
                    with Session(engine) as s, s.begin():
                        wbk.set_writeback(s, cm, settings, False)
                    _flash("success", "Write-back turned off.")
            else:
                wb_word = st.text_input(f"Type {wbk.ENABLE_WORD} to let the agent write to the SharePoint plan",
                                        key="pc_wb_word")
                if st.button("Turn write-back on", key="pc_wb_on", disabled=not wb_word):
                    try:
                        with Session(engine) as s, s.begin():
                            wbk.set_writeback(s, cm, settings, True, confirm=wb_word)
                        _flash("success", "Write-back turned on: the agent writes on its next run.")
                    except Exception as exc:  # noqa: BLE001
                        _fail(exc)
