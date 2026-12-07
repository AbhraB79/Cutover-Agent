"""The code-built brief behind the chat's cutover_brief tool (pure facts; no routing any more)."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from sqlalchemy.orm import Session

from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.leader_brief import OFFER, build_brief, hm
from cutover.engine.queries import ForecastView, snapshot

from chat_helpers import NOW, T1, build, settings

LEAD, CM = Principal(Role.LEADERSHIP), Principal(Role.CUTOVER_MANAGER)


def fv(**kw) -> ForecastView:
    base = dict(available=True, planned_end=NOW, forecast_end=NOW, slip_min=75, lower_bound=False,
                threshold_min=30, anchor=None, critical_path=(), cannot_forecast_total=0)
    return ForecastView(**{**base, **kw})


def test_hours_and_minutes() -> None:
    assert (hm(0), hm(5), hm(75), hm(600)) == ("0 h 00 min", "0 h 05 min", "1 h 15 min", "10 h 00 min")


@pytest.fixture
def snap(tmp_path):
    engine, ro, _, _ = build(tmp_path)
    with Session(ro) as s:
        yield snapshot(s, LEAD, NOW, settings()), snapshot(s, CM, NOW, settings())
    engine.dispose()
    ro.dispose()


def test_leadership_brief_is_three_sentences_with_the_offer(snap) -> None:  # noqa: ANN001
    lead, _ = snap
    b = build_brief(lead, LEAD)
    overdue = [r for r in lead.rows if r.overdue]
    crit = sum(r.critical for r in overdue)
    assert b.text.startswith(f"{len(overdue)} tasks are overdue, {crit} of them critical. The cutover end is ")
    assert b.text.endswith(OFFER) and len(re.findall(r"[.?](?:\s|$)", b.text)) == 3
    assert b.offer and (b.overdue, b.critical_overdue) == (len(overdue), crit)
    assert [r.task_id for r in b.rows] == [r.task_id for r in sorted(overdue, key=lambda r: (-r.minutes_late,
                                                                                            r.task_id))]


def test_cutover_manager_brief_has_no_offer(snap) -> None:  # noqa: ANN001
    _, cm = snap
    b = build_brief(cm, CM)
    assert not b.offer and OFFER not in b.text and b.rows


def test_one_sentence_when_nothing_is_overdue(snap) -> None:  # noqa: ANN001
    lead, _ = snap
    quiet = replace(lead, rows=[replace(r, overdue=False, minutes_late=0) for r in lead.rows], forecast=fv(slip_min=0))
    b = build_brief(quiet, LEAD)
    assert b.text == "No tasks are overdue, and the cutover end is forecast on time." and not b.offer


@pytest.mark.parametrize("view,clause", [
    (fv(slip_min=75), "The cutover end is forecast 1 h 15 min late."),
    (fv(slip_min=75, lower_bound=True), "The cutover end is forecast at least 1 h 15 min late."),
    (fv(slip_min=-10), "The cutover end is forecast on time."),
    (fv(available=False, slip_min=None, cannot_forecast_total=3),
     "The cutover end cannot be forecast yet (3 tasks lack schedule data)."),
])
def test_forecast_sentence(snap, view: ForecastView, clause: str) -> None:  # noqa: ANN001
    lead, _ = snap
    assert clause in build_brief(replace(lead, forecast=view), LEAD).text


def test_auto_summary_tasks_are_not_counted(snap) -> None:  # noqa: ANN001
    lead, _ = snap
    first = next(r for r in lead.rows if r.overdue)
    b = build_brief(replace(lead, rows=[replace(first, auto_summary=True)] +
                            [r for r in lead.rows if r is not first]), LEAD)
    assert first.task_id not in [r.task_id for r in b.rows]


def test_other_roles_never_get_the_brief(snap) -> None:  # noqa: ANN001
    lead, _ = snap
    with pytest.raises(AccessError):
        build_brief(lead, Principal(Role.ASSIGNEE, email=T1))
