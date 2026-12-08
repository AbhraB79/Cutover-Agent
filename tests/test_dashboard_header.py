"""Phase 16 Dashboard header: hero (progress ring + status bar + legend), attention cards, forecast card.

The view model (ui/dashboard_header.build_header) is pure and tested directly; the page tests check
what reaches the viewer (labels, counts, tooltips, full dates) and that role access is unchanged.
"""

import dataclasses
import re
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from chat_helpers import INJECTION_NAME, NOW, T1, T2, settings
from cutover.engine.access import Principal, Role
from cutover.engine.categories import DESCRIPTION, LABEL, ORDER, PROGRESS_LABEL, Category
from cutover.engine.queries import ForecastView, forecast_kpis, kpis, snapshot, work_rows
from cutover.ui import dashboard_header as dh
from cutover.ui import theme
from test_ui_sections import _page, ui  # noqa: F401 - shared page fixture

IST = ZoneInfo("Asia/Kolkata")
FULL_DATE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")


def k_of(**counts) -> dict:
    """A kpis()-shaped dict: six category counts, total, pct_complete, overdue, critical_overdue."""
    cats = {str(c): counts.get(str(c), 0) for c in ORDER}
    total = sum(cats.values())
    return {"total": total, **cats,
            "pct_complete": round(100 * cats["completed"] / total, 1) if total else 0.0,
            "overdue": counts.get("overdue", 0), "critical_overdue": counts.get("critical_overdue", 0)}


def fv_of(slip: int | None, *, threshold: int = 30, available: bool = True, lower_bound: bool = False,
          cannot: int = 0, anchor: datetime | None = datetime(2026, 12, 8, 8, 0, tzinfo=IST)) -> ForecastView:
    planned = datetime(2026, 12, 9, 4, 34, tzinfo=IST)
    return ForecastView(available=available, planned_end=planned if available else None,
                        forecast_end=planned + timedelta(minutes=slip or 0) if available and slip is not None
                        else None, slip_min=slip, lower_bound=lower_bound, threshold_min=threshold, anchor=anchor,
                        critical_path=(), cannot_forecast_total=cannot)


def snap_of(engine, principal: Principal):
    with Session(engine) as s:
        return snapshot(s, principal, NOW, settings())


def header(at) -> dict[str, list[tuple[str, str, str]]]:
    """Container key -> [(element type, text, tooltip)] for everything under a 'dash*' key."""
    out: dict[str, list[tuple[str, str, str]]] = {}

    def walk(node, key: str) -> None:  # noqa: ANN001
        for c in getattr(node, "children", {}).values():
            block_id = getattr(getattr(c, "proto", None), "id", "") or ""
            k = block_id.rsplit("-", 1)[-1] if block_id else key
            if k.startswith("dash") and c.type in ("html", "markdown", "caption"):
                p = c.proto
                out.setdefault(k, []).append((c.type, p.body, getattr(p, "help", "")))
            walk(c, k)

    walk(at._tree, "")
    return out


# --- hero ---------------------------------------------------------------------------------------------


def test_legend_lists_all_six_categories_in_readiness_order_with_readiness_labels():
    hero = dh.build_hero(k_of(ready_notified=4, waiting=1, completed=2))
    assert [s.category for s in hero.legend] == list(ORDER)
    assert [s.label for s in hero.legend] == [LABEL[c] for c in ORDER]  # identical to the Readiness tabs
    assert [s.help for s in hero.legend] == [DESCRIPTION[c] for c in ORDER]
    assert [s.count for s in hero.legend] == [4, 1, 0, 0, 0, 2]
    assert [s.fill for s in hero.legend] == [theme.STATUS_FILL[c] for c in ORDER]  # chart colours
    assert [s.hatched for s in hero.legend] == [False, False, True, False, True, False]  # as in the charts


def test_zero_segments_are_left_out_of_the_bar_but_listed_in_the_legend():
    hero = dh.build_hero(k_of(ready_notified=4, waiting=1))
    assert [s.category for s in hero.bar] == [Category.READY_NOTIFIED, Category.WAITING]
    assert {s.category for s in hero.legend if s.count == 0} == {Category.BLOCKED, Category.UNASSIGNED,
                                                                Category.HELD, Category.COMPLETED}
    html = dh.bar_html(hero)
    assert html.count('class="cut-seg') == 2 and "Blocked" not in html
    assert all(LABEL[c] in "".join(dh.legend_markdown(s) for s in hero.legend) for c in ORDER)
    assert "Blocked **0**" in dh.legend_markdown(hero.legend[2])


def test_captions_and_ring():
    hero = dh.build_hero(k_of(ready_notified=3, completed=2))
    assert hero.caption_total == "5 tasks by status" and hero.caption_completed == "2 of 5 completed"
    assert hero.progress_pct == 40.0
    ring = dh.ring_html(hero)
    assert "conic-gradient" in ring and "40%" in ring and f'aria-label="{PROGRESS_LABEL}: 40%"' in ring


def test_empty_view_has_an_empty_bar_and_a_full_legend():
    hero = dh.build_hero(k_of())
    assert hero.bar == () and len(hero.legend) == 6 and hero.progress_pct == 0
    assert "cut-statusbar-empty" in dh.bar_html(hero)


def test_percentages_come_from_the_shared_classifier(ui):
    rows = snap_of(ui, Principal(Role.LEADERSHIP)).rows
    by_classifier = Counter(r.group for r in work_rows(rows))  # TaskRow.group = categories.classify()
    hero = dh.build_hero(kpis(rows))
    assert {s.category: s.count for s in hero.legend} == {c: by_classifier[c] for c in ORDER}
    assert hero.total == sum(by_classifier.values())
    assert sum(s.pct for s in hero.bar) == pytest.approx(100.0)
    for s in hero.legend:
        assert s.pct == pytest.approx(100 * by_classifier[s.category] / hero.total)


def test_auto_summary_tasks_stay_out_of_every_count(ui):
    rows = snap_of(ui, Principal(Role.LEADERSHIP)).rows
    plain = dh.build_header(kpis(rows), forecast_kpis(rows), None, IST)
    marked = [dataclasses.replace(rows[0], auto_summary=True), *rows[1:]]
    summary = dh.build_header(kpis(marked), forecast_kpis(marked), None, IST)
    assert summary.hero.total == plain.hero.total - 1
    assert sum(s.count for s in summary.hero.legend) == summary.hero.total


# --- attention cards ------------------------------------------------------------------------------------


def test_attention_cards_zero_is_green_with_words():
    cards = {c.key: c for c in dh.build_attention(k_of(ready_notified=2, completed=1))}
    assert [c.label for c in cards.values()] == ["Overdue", "Critical overdue", LABEL[Category.BLOCKED]]
    assert all(c.tone == dh.OK and c.value == 0 for c in cards.values())
    assert cards["overdue"].note == "Nothing past its planned end"
    assert cards["critical"].note == "None critical or on the critical path"
    assert cards["blocked"].note == "Nothing blocked or on hold"
    assert all(c.help and c.icon for c in cards.values())


def test_attention_cards_non_zero_are_red_with_ratios_of_open_tasks():
    k = k_of(ready_notified=3, blocked=1, completed=2, overdue=2, critical_overdue=1)  # 4 open tasks
    cards = {c.key: c for c in dh.build_attention(k)}
    assert all(c.tone == dh.ALERT for c in cards.values())
    assert cards["overdue"].note == "50% of 4 open tasks"
    assert cards["critical"].note == "1 of 2 overdue tasks are critical"
    assert cards["blocked"].note == "25% of 4 open tasks (incl. on hold, quarantined)"
    assert dh.attention_html(cards["overdue"]) == ('<div class="cut-card-value">2</div>'
                                                   '<div class="cut-card-note">50% of 4 open tasks</div>')


# --- forecast card --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("slip", "lower", "state", "tone", "badge"), [
    (1155, False, dh.SLIPPING, dh.ALERT, "Slip +19 h 15 min"),
    (30, False, dh.SLIPPING, dh.ALERT, "Slip +30 min"),           # at the threshold counts as slipping
    (12, False, dh.BELOW_THRESHOLD, dh.WARN, "Slip +12 min"),
    (0, False, dh.ON_PLAN, dh.OK, "On plan"),
    (-25, False, dh.AHEAD, dh.OK, "Ahead 25 min"),
    (95, True, dh.SLIPPING, dh.ALERT, "Slip ≥ +1 h 35 min"),
])
def test_slip_badge_states(slip, lower, state, tone, badge):
    card = dh.build_forecast(fv_of(slip, lower_bound=lower), at_risk=3, tz=IST)
    assert (card.state, card.tone, card.badge) == (state, tone, badge)
    assert card.planned_end == "2026-12-09 04:34"
    assert FULL_DATE.fullmatch(card.forecast_end.removeprefix("≥ "))
    assert card.forecast_end.startswith("≥ ") == lower
    html = dh.forecast_html(card)
    assert badge in html and card.planned_end in html and card.forecast_end in html and "…" not in html


def test_slipping_note_names_the_threshold_and_below_says_below():
    assert "At or over the 30 min threshold" in dh.build_forecast(fv_of(45), 0, IST).note
    assert "Below the 30 min threshold" in dh.build_forecast(fv_of(5), 0, IST).note


@pytest.mark.parametrize("fv", [fv_of(None, available=False, cannot=7), fv_of(None, cannot=2)])
def test_cannot_forecast_never_guesses(fv):
    card = dh.build_forecast(fv, at_risk=0, tz=IST)
    assert (card.state, card.tone, card.badge) == (dh.CANNOT, dh.NEUTRAL, "Cannot forecast")
    assert card.planned_frac is None and card.forecast_frac is None
    html = dh.forecast_html(card)
    assert "cut-fc-bar" not in html and "Cannot forecast" in html


def test_cannot_forecast_without_anchor_says_how_to_fix():
    card = dh.build_forecast(fv_of(None, available=False, cannot=7, anchor=None), at_risk=0, tz=IST)
    assert "Set CUTOVER_START" in card.note and "7 task(s) cannot be forecast" in card.note


def test_forecast_bar_positions_and_footer():
    card = dh.build_forecast(fv_of(60, cannot=2), at_risk=4, tz=IST)
    assert 0 < card.planned_frac < card.forecast_frac == 1.0
    assert card.footer == "4 tasks at risk · 2 cannot be forecast" and card.partial
    no_anchor = dh.build_forecast(fv_of(60, anchor=None), at_risk=0, tz=IST)
    assert no_anchor.planned_frac is None  # no start known: no bar, the dates still show
    with_start = dh.build_forecast(fv_of(60, anchor=None), 0, IST, start=datetime(2026, 12, 8, 8, 0, tzinfo=IST))
    assert with_start.planned_frac == pytest.approx(card.planned_frac)


def test_slip_and_duration_text():
    assert dh.slip_text(1155) == "+19 h 15 min" and dh.slip_text(-25) == "-25 min"
    assert dh.slip_text(0) == "0 min" and dh.slip_text(None) == "-"
    assert dh.duration_text(-60) == "1 h 0 min"


# --- the page ---------------------------------------------------------------------------------------------


def test_dashboard_header_shows_hero_cards_and_forecast_with_tooltips(ui):
    h = header(_page("dashboard.py", "Leadership"))
    legend = [(text, tip) for kind, text, tip in h["dashhero_legend"] if kind == "markdown"]
    assert len(legend) == 6
    for (text, tip), c in zip(legend, ORDER, strict=True):
        assert f"{LABEL[c]} **" in text and tip == DESCRIPTION[c]
    assert ("markdown", f"**{PROGRESS_LABEL}**") in [(k, t) for k, t, _ in h["dashhero_ring"]]
    assert any(t == "**5 tasks by status**" and tip for _, t, tip in h["dashhero_bars"])
    assert ("caption", "0 of 5 completed", "") in h["dashhero_bars"]
    cards = [k for k in h if k.startswith("dashcard_")]
    assert cards == ["dashcard_alert_overdue", "dashcard_alert_critical", "dashcard_ok_blocked"]
    assert all(h[k][0][2] for k in cards), "every attention card keeps its tooltip"
    [forecast] = [k for k in h if k.startswith("dashforecast_")]
    body = next(t for kind, t, _ in h[forecast] if kind == "html")
    assert len(FULL_DATE.findall(body)) == 2 and "Slip +" in body and "tasks at risk" in body


def test_header_html_carries_no_plan_text(ui):
    """Task D's name is a prompt-injection attempt: it must never reach the header HTML."""
    h = header(_page("dashboard.py", "Leadership"))
    text = " ".join(t for items in h.values() for _, t, _ in items)
    assert INJECTION_NAME not in text and "SYSTEM:" not in text and "@" not in text


def test_role_access_unchanged_assignee_sees_only_own_tasks(ui):
    """Leadership counts every task; an Assignee only their own (engine.access, unchanged)."""
    lead = header(_page("dashboard.py", "Leadership"))
    own = header(_page("dashboard.py", "Assignee", email=T1))
    expected = kpis(snap_of(ui, Principal(Role.ASSIGNEE, T1)).rows)["total"]
    assert any(t == "**5 tasks by status**" for _, t, _ in lead["dashhero_bars"])
    assert any(t == f"**{expected} tasks by status**" for _, t, _ in own["dashhero_bars"])
    assert expected < 5
    assert kpis(snap_of(ui, Principal(Role.CUTOVER_MANAGER, T2)).rows)["total"] == 5
