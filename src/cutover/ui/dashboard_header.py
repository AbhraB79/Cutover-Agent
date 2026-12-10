"""Dashboard header (Phase 16): hero card, three attention cards and the schedule forecast card.

Two halves, so the logic is testable without a browser:
- build_header(): a PURE view model. Every number comes from engine.queries (kpis(), forecast_kpis(),
  ForecastView), i.e. from the shared Phase 14 classifier; this module only adds simple ratios
  (count / total, overdue / open, positions on the forecast bar). Auto summary tasks are already
  left out by kpis() / forecast_kpis() (queries.work_rows).
- render_header(): Streamlit containers keyed so theme.HEADER_CSS can style them (accent colour,
  wrapping), st.markdown(help=...) for the native tooltips, st.html for the ring, bars and badge.

WHY only our own text in the HTML: labels, counts, dates and durations are built here; no plan text,
task name, comment or email address ever reaches the HTML (golden rule 3), and every value still
goes through html.escape. Colour is never the only cue: every coloured thing carries a label,
an icon or a note.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo
from html import escape

import streamlit as st

from cutover.engine.categories import DESCRIPTION as CATEGORY_DESCRIPTION
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import (
    OVERDUE_DESCRIPTION,
    OVERDUE_LABEL,
    PROGRESS_DESCRIPTION,
    PROGRESS_LABEL,
    Category,
)
from cutover.engine.queries import ForecastView
from cutover.ui import theme

TASKS_HELP = "Every task in your view, Auto summary tasks excluded. Each task is in exactly one category."
CRITICAL_OVERDUE_LABEL = "Critical overdue"
CRITICAL_OVERDUE_HELP = "Overdue and critical (Critical=Y or on the critical path)."
BLOCKED_LABEL = CATEGORY_LABEL[Category.BLOCKED]
FORECAST_TITLE = "Schedule forecast (FR-11)"
FORECAST_HELP = ("Planned vs forecast cutover end, computed by the agent's code (critical-path method), never by "
                 "the LLM. Tasks without enough schedule data are never guessed: they are counted as "
                 "'cannot be forecast'.")

# tones: the accent / badge colour, always shown together with a label and a note
ALERT, OK, WARN, NEUTRAL = "alert", "ok", "warn", "neutral"
TONE_COLOR = {ALERT: "red", OK: "green", WARN: "orange", NEUTRAL: "gray"}  # theme.STREAMLIT_COLORS names
HATCHED = frozenset(theme.STATUS_PATTERN)  # Held by pause / Blocked are hatched, as in the charts

# badge states of the forecast card
SLIPPING, BELOW_THRESHOLD, ON_PLAN, AHEAD, CANNOT = "slipping", "below_threshold", "on_plan", "ahead", "cannot"


def pct(part: int | float, whole: int | float) -> float:
    """part / whole in percent, 0 when whole is 0 (a simple ratio; never a computed KPI)."""
    return 100.0 * part / whole if whole else 0.0


def duration_text(minutes: int) -> str:
    """'19 h 15 min' / '25 min' (no sign): durations are shown in full."""
    hours, mins = divmod(abs(minutes), 60)
    return f"{hours} h {mins} min" if hours else f"{mins} min"


def slip_text(minutes: int | None) -> str:
    """'+19 h 15 min', '-25 min', '0 min', '-' when unknown."""
    if minutes is None:
        return "-"
    sign = "+" if minutes > 0 else "-" if minutes < 0 else ""
    return sign + duration_text(minutes)


# --- view model -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    category: Category
    label: str        # categories.LABEL: identical to the Readiness tabs
    count: int
    pct: float        # count / total
    fill: str         # theme.STATUS_FILL, as in the charts
    icon: str         # theme.STATUS_ICON
    hatched: bool
    help: str         # categories.DESCRIPTION


@dataclass(frozen=True)
class Hero:
    total: int
    completed: int
    progress_pct: float           # kpis()['pct_complete']
    legend: tuple[Segment, ...]   # ALL six, zeros included, categories.ORDER
    bar: tuple[Segment, ...]      # the non-zero ones only, same order

    @property
    def caption_total(self) -> str:
        return f"{self.total} tasks by status"

    @property
    def caption_completed(self) -> str:
        return f"{self.completed} of {self.total} completed"


@dataclass(frozen=True)
class AttentionCard:
    key: str
    label: str
    icon: str
    value: int
    note: str
    tone: str
    help: str


@dataclass(frozen=True)
class ForecastCard:
    state: str                     # SLIPPING / BELOW_THRESHOLD / ON_PLAN / AHEAD / CANNOT
    tone: str
    badge: str                     # "Slip +19 h 15 min", "On plan", "Cannot forecast", ...
    note: str
    planned_end: str               # full "YYYY-MM-DD HH:MM" in the app time zone, "" when unknown
    forecast_end: str              # with "≥ " when the forecast is a lower bound
    at_risk: int
    cannot_forecast: int
    planned_frac: float | None     # positions on the bar (0..1); None = no bar (missing data)
    forecast_frac: float | None
    partial: bool                  # some tasks cannot be forecast and are not in the numbers

    @property
    def footer(self) -> str:
        return f"{self.at_risk} tasks at risk · {self.cannot_forecast} cannot be forecast"


@dataclass(frozen=True)
class HeaderModel:
    hero: Hero
    attention: tuple[AttentionCard, ...]
    forecast: ForecastCard | None  # None when the snapshot carries no forecast


def build_hero(k: dict) -> Hero:
    total = int(k["total"])
    legend = tuple(Segment(c, CATEGORY_LABEL[c], int(k[str(c)]), pct(k[str(c)], total), theme.STATUS_FILL[c],
                           theme.STATUS_ICON[c], str(c) in HATCHED, CATEGORY_DESCRIPTION[c]) for c in CATEGORY_ORDER)
    return Hero(total=total, completed=int(k[str(Category.COMPLETED)]), progress_pct=float(k["pct_complete"]),
                legend=legend, bar=tuple(s for s in legend if s.count > 0))


def build_attention(k: dict) -> tuple[AttentionCard, ...]:
    """Overdue, Critical overdue, Blocked. Red accent when non-zero, green when zero; the note says it in words."""
    open_ = int(k["total"]) - int(k[str(Category.COMPLETED)])
    overdue, critical, blocked = int(k["overdue"]), int(k["critical_overdue"]), int(k[str(Category.BLOCKED)])
    overdue_note = (f"{pct(overdue, open_):.0f}% of {open_} open tasks" if overdue
                    else "Nothing past its planned end")
    critical_note = (f"{critical} of {overdue} overdue tasks are critical" if critical
                     else "None critical or on the critical path")
    blocked_note = (f"{pct(blocked, open_):.0f}% of {open_} open tasks (incl. on hold, quarantined)" if blocked
                    else "Nothing blocked or on hold")
    return (
        AttentionCard("overdue", OVERDUE_LABEL, "⏰", overdue, overdue_note, ALERT if overdue else OK,
                      OVERDUE_DESCRIPTION),
        AttentionCard("critical", CRITICAL_OVERDUE_LABEL, "⚠", critical, critical_note, ALERT if critical else OK,
                      CRITICAL_OVERDUE_HELP),
        AttentionCard("blocked", BLOCKED_LABEL, theme.STATUS_ICON[Category.BLOCKED], blocked, blocked_note,
                      ALERT if blocked else OK, CATEGORY_DESCRIPTION[Category.BLOCKED]),
    )


def _fmt(dt: datetime | None, tz: tzinfo) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


def _positions(start: datetime | None, planned: datetime | None,
               forecast: datetime | None) -> tuple[float | None, float | None]:
    """Where planned end and forecast end sit on a bar from the cutover start to the later of the two."""
    if start is None or planned is None or forecast is None:
        return None, None
    span = (max(planned, forecast) - start).total_seconds()
    if span <= 0:
        return None, None
    clamp = lambda x: min(1.0, max(0.0, x))  # noqa: E731
    return clamp((planned - start).total_seconds() / span), clamp((forecast - start).total_seconds() / span)


def review_note(awaiting: int) -> str:
    """feat-review-gate: the forecast starts held tasks at 'now' (forecast.py), i.e. it assumes the review
    happens now. Said on the card only when some task is held (empty otherwise: nothing else changes)."""
    return f" {awaiting} tasks awaiting review: the forecast assumes they are released now." if awaiting > 0 else ""


def build_forecast(fv: ForecastView, at_risk: int, tz: tzinfo, start: datetime | None = None,
                   awaiting: int = 0) -> ForecastCard:
    """The badge state comes from the engine (fv.available, fv.slipping, fv.slip_min); 'cannot forecast'
    when data is missing, never a guess. start: the cutover start for the bar (fv.anchor if None).
    awaiting: queries.awaiting_review() (forecast_kpis key 'awaiting_review')."""
    cannot = fv.cannot_forecast_total
    if not fv.available or fv.slip_min is None:
        hint = " Set CUTOVER_START, or give root tasks a planned start." if fv.anchor is None else ""
        return ForecastCard(CANNOT, NEUTRAL, "Cannot forecast",
                            f"No task has enough schedule data ({cannot} task(s) cannot be forecast).{hint}"
                            + review_note(awaiting),
                            _fmt(fv.planned_end, tz), "", at_risk, cannot, None, None, partial=False)
    at_least = "≥ " if fv.lower_bound else ""
    slip = fv.slip_min
    if fv.slipping:
        state, tone, badge = SLIPPING, ALERT, f"Slip {at_least}{slip_text(slip)}"
        note = f"At or over the {fv.threshold_min} min threshold (FORECAST_SLIP_THRESHOLD_MIN)."
    elif slip > 0:
        state, tone, badge = BELOW_THRESHOLD, WARN, f"Slip {at_least}{slip_text(slip)}"
        note = f"Below the {fv.threshold_min} min threshold."
    elif slip == 0:
        state, tone, badge, note = ON_PLAN, OK, "On plan", "Forecast cutover end is on plan."
    else:
        state, tone, badge = AHEAD, OK, f"Ahead {duration_text(slip)}"
        note = "Forecast cutover end is ahead of plan."
    if fv.lower_bound:
        note += " ≥ = lower bound: a blocked / on-hold task (or one with an unknown start) feeds the end."
    note += review_note(awaiting)
    p_frac, f_frac = _positions(start or fv.anchor, fv.planned_end, fv.forecast_end)
    return ForecastCard(state, tone, badge, note, _fmt(fv.planned_end, tz), at_least + _fmt(fv.forecast_end, tz),
                        at_risk, cannot, p_frac, f_frac, partial=cannot > 0)


def build_header(k: dict, fk: dict, fv: ForecastView | None, tz: tzinfo,
                 start: datetime | None = None) -> HeaderModel:
    """k = queries.kpis(rows), fk = queries.forecast_kpis(rows), fv = snapshot.forecast."""
    return HeaderModel(build_hero(k), build_attention(k),
                       build_forecast(fv, int(fk["at_risk"]), tz, start, int(fk.get("awaiting_review", 0)))
                       if fv is not None else None)


# --- HTML (pure, tested) -----------------------------------------------------------------------------


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def ring_html(hero: Hero) -> str:
    """CSS conic-gradient ring (no chart library): Completed colour on the grid colour, % in the serif voice."""
    p = max(0.0, min(100.0, hero.progress_pct))
    fill, track = theme.STATUS_FILL[Category.COMPLETED], theme.GRID
    return (f'<div class="cut-ring" role="img" aria-label="{_e(PROGRESS_LABEL)}: {p:.0f}%" '
            f'style="background: conic-gradient({fill} 0 {p:.1f}%, {track} {p:.1f}% 100%)">'
            f'<div class="cut-ring-centre"><span class="cut-ring-value">{p:.0f}%</span></div></div>')


def bar_html(hero: Hero) -> str:
    """One stacked bar of the non-zero categories (2 px gaps in theme.HEADER_CSS)."""
    if not hero.bar:
        return '<div class="cut-statusbar cut-statusbar-empty" role="img" aria-label="No tasks"></div>'
    parts = []
    for s in hero.bar:
        title = f"{s.icon} {s.label}: {s.count} ({s.pct:.0f}%)"
        cls = "cut-seg cut-hatch" if s.hatched else "cut-seg"
        parts.append(f'<div class="{cls}" title="{_e(title)}" aria-label="{_e(title)}" '
                     f'style="flex-grow: {s.count}; background-color: {s.fill}"></div>')
    label = "; ".join(f"{s.label} {s.count}" for s in hero.bar)
    return f'<div class="cut-statusbar" role="img" aria-label="{_e(label)}">{"".join(parts)}</div>'


def legend_markdown(s: Segment) -> str:
    """One legend entry: swatch (hatched like the bar), icon, label, count (zeros included)."""
    cls = "cut-swatch cut-hatch" if s.hatched else "cut-swatch"
    return (f'<span class="{cls}" style="background-color: {s.fill}"></span>'
            f'{_e(s.icon)} {_e(s.label)} **{s.count}**')


def attention_html(card: AttentionCard) -> str:
    return (f'<div class="cut-card-value">{card.value}</div>'
            f'<div class="cut-card-note">{_e(card.note)}</div>')


def forecast_html(card: ForecastCard) -> str:
    _, background, text = theme.STREAMLIT_COLORS[TONE_COLOR[card.tone]]
    badge = (f'<span class="cut-badge" style="background-color: {background}; color: {text}">'
             f'{_e(card.badge)}</span>')
    out = [f'<div class="cut-fc-head">{badge}<span class="cut-fc-note">{_e(card.note)}</span></div>']
    if card.planned_frac is not None and card.forecast_frac is not None:
        lo, hi = sorted((card.planned_frac, card.forecast_frac))
        slip_colour = theme.STREAMLIT_COLORS[TONE_COLOR[card.tone]][0]
        out.append('<div class="cut-fc-bar" role="img" aria-label="Planned end to forecast end">'
                   f'<div class="cut-fc-plan" style="width: {100 * lo:.1f}%; background-color: {theme.SERIES_1}">'
                   '</div>'
                   f'<div class="cut-fc-slip" style="left: {100 * lo:.1f}%; width: {100 * (hi - lo):.1f}%; '
                   f'background-color: {slip_colour}"></div>'
                   f'<div class="cut-fc-mark" style="left: {100 * card.planned_frac:.1f}%"></div></div>')
    if card.planned_end or card.forecast_end:
        out.append('<div class="cut-fc-dates">'
                   f'<div><span class="cut-fc-k">Planned end</span> <span class="cut-fc-v">'
                   f'{_e(card.planned_end or "unknown")}</span></div>'
                   f'<div><span class="cut-fc-k">Forecast end</span> <span class="cut-fc-v">'
                   f'{_e(card.forecast_end or "cannot forecast")}</span></div></div>')
    out.append(f'<div class="cut-fc-foot">{_e(card.footer)}</div>')
    return "".join(out)


# --- Streamlit ------------------------------------------------------------------------------------------


def render_header(model: HeaderModel) -> None:
    """Hero card, attention cards, forecast card. Keys carry the tone (theme.HEADER_CSS styles them)."""
    hero = model.hero
    with st.container(border=True, key="dashhero"):
        with st.container(horizontal=True, wrap=True, gap="medium", key="dashhero_row"):
            with st.container(key="dashhero_ring", width=150):
                st.html(ring_html(hero))
                st.markdown(f"**{PROGRESS_LABEL}**", help=PROGRESS_DESCRIPTION, width="content")
            with st.container(key="dashhero_bars"):
                st.markdown(f"**{hero.caption_total}**", help=TASKS_HELP)
                st.html(bar_html(hero))
                with st.container(horizontal=True, wrap=True, gap="small", key="dashhero_legend"):
                    for s in hero.legend:
                        st.markdown(legend_markdown(s), unsafe_allow_html=True, help=s.help, width="content")
                st.caption(hero.caption_completed)
    with st.container(horizontal=True, wrap=True, gap="small", key="dashattn"):
        for card in model.attention:
            with st.container(border=True, key=f"dashcard_{card.tone}_{card.key}"):
                st.markdown(f"{card.icon} **{card.label}**", help=card.help)
                st.html(attention_html(card))
    fc = model.forecast
    if fc is None:
        return
    with st.container(border=True, key=f"dashforecast_{fc.tone}"):
        st.markdown(f"**{FORECAST_TITLE}**", help=FORECAST_HELP)
        st.html(forecast_html(fc))
    if fc.partial:
        st.warning(f"⚠ Partial forecast: {fc.cannot_forecast} task(s) cannot be forecast and are not in these "
                   "numbers (see 'Cannot forecast' below).")
