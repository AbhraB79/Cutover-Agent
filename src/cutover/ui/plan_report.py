"""The plan validation / import report, shared by the Plan page and the Test lab (Phase 11),
so both show exactly the same view of a plan."""

from __future__ import annotations

from collections import Counter

import pandas as pd
import streamlit as st

from cutover.engine.plan_import import ImportReport


def _items_df(items) -> pd.DataFrame:
    return pd.DataFrame(
        [{"Sheet row": i.sheet_row, "Row #": i.row_no, "Task ID": i.task_id, "Code": i.code, "Message": i.message}
         for i in items]
    )


def render_report(report: ImportReport) -> None:
    if not report.ok:
        st.error(f"FAILED: {report.fatal}")
    c = report.counts
    cols = st.columns(8)
    for col, (label, key) in zip(cols, [
        ("Tasks", "tasks"), ("Section headers", "headers"), ("Invalid rows", "invalid"),
        ("Merged extra rows", "continuation_rows"), ("Dependencies", "dependencies"),
        ("Quarantined", "quarantined"), ("Errors", "errors"), ("Warnings", "warnings"),
    ], strict=True):
        col.metric(label, c.get(key, 0))

    if report.errors:
        st.markdown("**Errors**")
        st.dataframe(_items_df(report.errors), hide_index=True, width="stretch")
    if report.quarantined:
        st.markdown("**Quarantined tasks** (will never become ready until the plan is fixed and re-imported)")
        st.dataframe(pd.DataFrame([{"Task ID": k, "Reason": v} for k, v in report.quarantined.items()]),
                     hide_index=True, width="stretch")
    if report.extra_teams:
        st.markdown("**Additional teams from merged rows** (informational, not used for emails)")
        st.dataframe(pd.DataFrame([{"Task ID": k, "Additional team(s)": "; ".join(v)}
                                   for k, v in report.extra_teams.items()]), hide_index=True, width="stretch")
    if report.warnings:
        st.markdown("**Warnings by type**")
        by_code = Counter(w.code for w in report.warnings)
        for code, n in sorted(by_code.items(), key=lambda kv: -kv[1]):
            with st.expander(f"{code} — {n}"):
                st.dataframe(_items_df([w for w in report.warnings if w.code == code]),
                             hide_index=True, width="stretch")
