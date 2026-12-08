"""The plan validation / import report, shared by the Plan page and the Test lab (Phase 11),
so both show exactly the same view of a plan (Phase 10 layout: tiles visible, lists collapsed)."""

from __future__ import annotations

from collections import Counter

import pandas as pd
import streamlit as st

from cutover.engine.plan_import import ImportReport, summary_items
from cutover.ui.layout import section, tile_row


def _items_df(items) -> pd.DataFrame:
    return pd.DataFrame(
        [{"Sheet row": i.sheet_row, "Row #": i.row_no, "Task ID": i.task_id, "Code": i.code, "Message": i.message}
         for i in items],
        columns=["Sheet row", "Row #", "Task ID", "Code", "Message"],
    )


def render_report(report: ImportReport, prefix: str) -> None:
    """Tiles visible, lists collapsed. prefix keeps widget keys unique: the report renders twice
    (validation result and latest import)."""
    if not report.ok:
        st.error(f"FAILED: {report.fatal}")
    c = report.counts
    with tile_row(f"{prefix}_counts"):
        for label, key in [
            ("Tasks", "tasks"), ("Section headers", "headers"), ("Invalid rows", "invalid"),
            ("Merged extra rows", "continuation_rows"), ("Dependencies", "dependencies"),
            ("Quarantined", "quarantined"), ("Errors", "errors"), ("Warnings", "warnings"),
        ]:
            st.metric(label, c.get(key, 0))

    with section("Errors", "Rows the import rejected; fix them in the plan file and re-import",
                 key=f"{prefix}_errors", count=len(report.errors), icon=":material/error:"):
        if report.errors:
            st.dataframe(_items_df(report.errors), hide_index=True, width="stretch")
        else:
            st.caption("No errors.")
    with section("Quarantined tasks", "Never become ready until the plan is fixed and re-imported",
                 key=f"{prefix}_quarantine", count=len(report.quarantined), icon=":material/lock:"):
        if report.quarantined:
            st.dataframe(pd.DataFrame([{"Task ID": k, "Reason": v} for k, v in report.quarantined.items()]),
                         hide_index=True, width="stretch")
        else:
            st.caption("No task is quarantined.")
    summary = summary_items(report)
    with section("Summary tasks", "Parent Task ID / Completion Mode: errors (quarantined) and warnings",
                 key=f"{prefix}_summary", count=len(summary), icon=":material/account_tree:"):
        if summary:
            df = _items_df(summary)
            df.insert(0, "Level", [i.level for i in summary])
            st.dataframe(df, hide_index=True, width="stretch")
        else:
            st.caption("No summary-task errors or warnings.")
    with section("Additional teams for merged rows", "Extra teams from continuation rows (informational, "
                 "not used for emails)", key=f"{prefix}_extra", count=len(report.extra_teams),
                 icon=":material/group_add:"):
        if report.extra_teams:
            st.dataframe(pd.DataFrame([{"Task ID": k, "Additional team(s)": "; ".join(v)}
                                       for k, v in report.extra_teams.items()]), hide_index=True, width="stretch")
        else:
            st.caption("No merged rows with extra teams.")
    with section("Warnings by type", "Problems the import worked around, grouped by warning code",
                 key=f"{prefix}_warnings", count=len(report.warnings), icon=":material/warning:"):
        if report.warnings:
            by_code = sorted(Counter(w.code for w in report.warnings).items(), key=lambda kv: -kv[1])
            st.dataframe(pd.DataFrame([{"Code": c, "Count": n} for c, n in by_code]), hide_index=True)
            for tab, (code, _) in zip(st.tabs([f"{c} ({n})" for c, n in by_code]), by_code, strict=True):
                with tab:
                    st.dataframe(_items_df([w for w in report.warnings if w.code == code]),
                                 hide_index=True, width="stretch")
        else:
            st.caption("No warnings.")
