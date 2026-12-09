"""Definitions the chat's explain_terms tool reads (fix-chat-schedule-questions). Pure, read-only.

WHY one table in code: "what does Waiting mean?" must get the SAME wording the Dashboard uses,
so the readiness categories are imported from engine.categories (never copied). Statuses and a few
status meanings come from engine.categories.STATUS_DESCRIPTION (the Readiness page wording). Only a few
schedule terms had no description anywhere; they are written here once, matching what the engine does.
"""

from __future__ import annotations

from cutover.engine.categories import DESCRIPTION as CATEGORY_DESCRIPTION
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import (
    OVERDUE_DESCRIPTION,
    OVERDUE_LABEL,
    PROGRESS_DESCRIPTION,
    PROGRESS_LABEL,
    STATUS_DESCRIPTION,
    SUMMARY_DESCRIPTION,
)
from cutover.engine.status import ALL_STATUSES

TERMS: dict[str, str] = {
    "Critical": "A task marked Critical (Y) in the plan, or one on the forecast critical path.",
    "Critical path": "The chain of tasks that decides the cutover end: a delay on any of them delays the end.",
    "Slip": "How much later the forecast cutover end is than the planned end.",
    "Planned start / planned end": "The application's derived schedule: the plan's dates where the plan has them, "
                                   "otherwise derived from the cutover start along the predecessors. The Dashboard "
                                   "shows the same times.",
    "Cutover start": "The start time of the whole cutover: the Test lab runtime setting if set, otherwise "
                     "CUTOVER_START.",
    "Auto summary task": SUMMARY_DESCRIPTION,
    "Reviewed": "The plan's Reviewed column (Yes or No). Information only: no rule uses it.",
    "Category (plan column)": "The plan's free-text Category column. Information only: no rule uses it; it is "
                              "not the readiness category.",
    "Follow-up ladder": "What happens when a task is overdue: reminders to the assignee, then the backup, then the "
                        "Workstream Lead, then the Cutover Manager, then Leadership.",
    PROGRESS_LABEL: PROGRESS_DESCRIPTION,
}


def entries() -> list[dict[str, str]]:
    """Every term with its kind and meaning: categories first (Dashboard order), then statuses, then terms."""
    out = [{"term": CATEGORY_LABEL[c], "kind": "readiness category", "meaning": CATEGORY_DESCRIPTION[c]}
           for c in CATEGORY_ORDER]
    out.append({"term": OVERDUE_LABEL, "kind": "overlay on the categories", "meaning": OVERDUE_DESCRIPTION})
    out += [{"term": s, "kind": "task status", "meaning": STATUS_DESCRIPTION[s]} for s in ALL_STATUSES]
    out += [{"term": t, "kind": "term", "meaning": m} for t, m in TERMS.items()]
    return out


def _key(text: str) -> str:
    return " ".join(text.replace("-", " ").split()).casefold()


def lookup(term: str | None) -> list[dict[str, str]]:
    """All entries (term None or blank), else the entries whose name matches the term (case- and
    dash-insensitive, whole name first, then contains). Empty list = no such term."""
    every = entries()
    if not term or not term.strip():
        return every
    want = _key(term)
    exact = [e for e in every if _key(e["term"]) == want]
    return exact or [e for e in every if want in _key(e["term"]) or _key(e["term"]) in want]
