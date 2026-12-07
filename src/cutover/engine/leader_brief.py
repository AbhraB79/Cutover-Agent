"""The short overdue / schedule brief (FR-10), as FACTS for the chat's `cutover_brief` tool.

Pure: code counts overdue and critical-overdue tasks and words the forecast delay of the
cutover end; the chat model copies it (golden rule 1). Whether to give the brief is a prompt
rule (engine.chat), not a router: the first general overdue/schedule question gets at most
three sentences and the list is offered; every follow-up is answered as asked.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.queries import ForecastView, Snapshot, work_rows

BRIEF_ROLES = (Role.LEADERSHIP, Role.CUTOVER_MANAGER)
OFFER = "Would you like the list?"


@dataclass(frozen=True)
class BriefRow:
    task_id: str
    name: str
    owner: str
    minutes_late: int


@dataclass
class Brief:
    text: str  # at most three sentences, every number from code
    overdue: int = 0
    critical_overdue: int = 0
    delay_text: str = ""  # "1 h 15 min late" / "on time" / "cannot be forecast yet (...)"
    delay_min: int | None = None
    rows: list[BriefRow] = field(default_factory=list)  # overdue, worst first
    offer: bool = False  # Leadership: the text ends with "Would you like the list?"


def hm(minutes: int) -> str:
    """135 -> '2 h 15 min'."""
    return f"{minutes // 60} h {minutes % 60:02d} min"


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def forecast_clause(fv: ForecastView | None) -> str:
    """'forecast 1 h 05 min late' / 'forecast on time' / 'cannot be forecast yet (...)'."""
    if fv is None or not fv.available or fv.slip_min is None:
        n = fv.cannot_forecast_total if fv else 0
        why = f" ({n} {_plural(n, 'task lacks', 'tasks lack')} schedule data)" if n else ""
        return f"cannot be forecast yet{why}"
    if fv.slip_min <= 0:  # a lower bound may still turn late: say so instead of promising
        return "forecast on time so far (blocked or open work may still add delay)" if fv.lower_bound \
            else "forecast on time"
    return f"forecast {'at least ' if fv.lower_bound else ''}{hm(fv.slip_min)} late"


def build_brief(snap: Snapshot, principal: Principal) -> Brief:
    """The code-built brief. Only Leadership and the Cutover Manager get it (enforced here)."""
    if principal.role not in BRIEF_ROLES:
        raise AccessError("the brief is for Leadership and the Cutover Manager only")
    rows = sorted((r for r in work_rows(snap.rows) if r.overdue), key=lambda r: (-r.minutes_late, r.task_id))
    out = [BriefRow(r.task_id, r.name, r.owner or "-", r.minutes_late) for r in rows]
    fc = forecast_clause(snap.forecast)
    fv = snap.forecast
    delay_min = fv.slip_min if fv is not None and fv.available else None
    end = f"the cutover end {fc}" if fc.startswith("cannot") else f"the cutover end is {fc}"
    critical = sum(r.critical for r in rows)
    if not rows:
        return Brief(text=f"No tasks are overdue, and {end}.", delay_text=fc.removeprefix("forecast "),
                     delay_min=delay_min)
    first = (f"{len(rows)} {_plural(len(rows), 'task is', 'tasks are')} overdue, "
             f"{critical} of {_plural(len(rows), 'it', 'them')} critical.")
    second = end[0].upper() + end[1:] + "."
    offer = principal.role == Role.LEADERSHIP
    text = f"{first} {second} {OFFER}" if offer else f"{first} {second}"
    return Brief(text=text, overdue=len(rows), critical_overdue=critical, delay_text=fc.removeprefix("forecast "),
                 delay_min=delay_min, rows=out, offer=offer)
