"""Plotly figures for the dashboard (FR-13). Pure builders: rows in, figure out.

Colours follow the dataviz reference palette and were checked with its validator:
status groups use the fixed status steps (good / serious / critical) plus three
categorical slots, in a stack order whose adjacent pairs pass the colour-blind and
normal-vision checks. Light and dark are separate selected steps, not a flip.
Identity is never colour alone: legend + hover on every chart, counts printed on the
bars, and every chart has a table view next to it on the page.

Ready is magenta (reference slot 5), not aqua: aqua next to the Completed green failed the
validator's normal-vision floor (ΔE 12.1 light / 11.6 dark, < 15). With magenta, Completed vs
Ready is ΔE 35.1 light / 38.2 dark (CVD 14.2 / 10.1), and every adjacent pair of the stack
order completed, in_progress, ready, waiting, on_hold, blocked passes in both modes. (The
status orange used for On hold sits just outside the dark lightness band; status steps are
fixed by the palette and never re-stepped.)
"""

from __future__ import annotations

from datetime import datetime

import plotly.graph_objects as go

from cutover.engine.queries import GROUP_LABEL, GROUPS, LADDER_STAGES, TaskRow

PALETTES = {
    "light": {"completed": "#0aac23", "in_progress": "#257de0", "ready": "#ee7fac", "waiting": "#6a4ce2",
              "on_hold": "#f18a59", "blocked": "#dc3c3d", "series1": "#257de0", "series2": "#f47230",
              "text2": "#666666", "grid": "#e6e6e6", "surface": "#ffffff", "now": "#9c9c9c", "on_fill": "#ffffff"},
    "dark": {"completed": "#0aac23", "in_progress": "#338ced", "ready": "#e24d8b", "waiting": "#9887ef",
             "on_hold": "#f18a59", "blocked": "#dc3c3d", "series1": "#338ced", "series2": "#e76624",
             "text2": "#9c9c9c", "grid": "#383838", "surface": "#191919", "now": "#666666", "on_fill": "#ffffff"},
}


def palette(mode: str | None) -> dict:
    return PALETTES["dark" if mode == "dark" else "light"]


def _layout(fig: go.Figure, pal: dict, *, height: int, legend: bool = True, **kw) -> go.Figure:
    fig.update_layout(
        height=height, margin={"l": 8, "r": 8, "t": 8, "b": 8}, bargap=0.35,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", hoverlabel={"namelength": -1},
        showlegend=legend, legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "title": None,
                                   "traceorder": "normal"}, **kw)
    fig.update_xaxes(gridcolor=pal["grid"], zeroline=False, tickfont={"color": pal["text2"]})
    fig.update_yaxes(gridcolor=pal["grid"], zeroline=False, tickfont={"color": pal["text2"]})
    return fig


def status_by(progress: list[dict], dim: str, mode: str | None) -> go.Figure:
    """100 % stacked horizontal bars: share of tasks per status group, per phase/stream."""
    pal = palette(mode)
    cats = [p[dim] for p in progress]
    fig = go.Figure()
    for g in GROUPS:
        counts = [p[g] for p in progress]
        totals = [p["total"] for p in progress]
        fig.add_bar(
            y=cats, x=[100 * c / t if t else 0 for c, t in zip(counts, totals, strict=True)], orientation="h",
            name=GROUP_LABEL[g], marker={"color": pal[g], "line": {"color": pal["surface"], "width": 2}},
            customdata=list(zip(counts, totals, strict=True)),
            # the count on each segment (blank for 0); label ink on a fill is white (palette)
            text=[str(c) if c else "" for c in counts], textposition="inside", insidetextanchor="middle",
            textfont={"color": pal["on_fill"], "size": 12}, constraintext="none",
            hovertemplate=f"%{{y}}<br>{GROUP_LABEL[g]}: %{{customdata[0]}} of %{{customdata[1]}} "
                          "(%{x:.0f}%)<extra></extra>")
    _layout(fig, pal, height=max(160, 46 * len(cats) + 70), barmode="stack")
    fig.update_xaxes(range=[0, 100], ticksuffix="%", dtick=25)
    fig.update_yaxes(autorange="reversed", automargin=True)
    return fig


def completion_curve(curve: dict[str, list[tuple[datetime, int]]], now: datetime, mode: str | None) -> go.Figure:
    """Cumulative completed tasks: planned (by planned end) vs actual (by actual end)."""
    pal = palette(mode)
    fig = go.Figure()
    for key, name, color, dash in (("planned", "Planned", pal["series2"], "dot"),
                                   ("actual", "Actual", pal["series1"], "solid")):
        pts = curve[key]
        fig.add_scatter(x=[t for t, _ in pts], y=[n for _, n in pts], mode="lines", name=name, line_shape="hv",
                        line={"color": color, "width": 2, "dash": dash},
                        hovertemplate=f"{name}: %{{y}} tasks by %{{x|%d %b %H:%M}}<extra></extra>")
    fig.add_vline(x=now, line={"color": pal["now"], "width": 1, "dash": "dash"})
    fig.add_annotation(x=now, y=1, yref="paper", text="now", showarrow=False, yanchor="bottom",
                       font={"color": pal["text2"], "size": 11})
    _layout(fig, pal, height=300, hovermode="x unified")
    fig.update_yaxes(title=None, rangemode="tozero")
    return fig


def overdue_bars(rows: list[TaskRow], mode: str | None, top: int = 20) -> go.Figure:
    """Minutes late per overdue task (worst first). One series: no legend; critical marked ★."""
    pal = palette(mode)
    late = sorted((r for r in rows if r.overdue), key=lambda r: -r.minutes_late)[:top]
    labels = [f"{'★ ' if r.critical else ''}{r.task_id}" for r in late]
    fig = go.Figure(go.Bar(
        y=labels, x=[r.minutes_late for r in late], orientation="h", marker={"color": pal["series1"]},
        marker_cornerradius=4, customdata=[[r.name, r.status, "critical" if r.critical else ""] for r in late],
        hovertemplate="%{y}: %{customdata[0]}<br>%{x} min late · %{customdata[1]} %{customdata[2]}<extra></extra>"))
    _layout(fig, pal, height=max(160, 26 * len(late) + 60), legend=False)
    fig.update_yaxes(autorange="reversed", automargin=True)
    fig.update_xaxes(title=None, ticksuffix=" min", rangemode="tozero")
    return fig


def ladder_bars(counts: dict[str, int], mode: str | None) -> go.Figure:
    """Tasks per follow-up stage. One series in one colour: the x axis names every stage
    (a 9-step blue ramp fails the palette validator's adjacent-step check)."""
    pal = palette(mode)
    stages = list(LADDER_STAGES)
    fig = go.Figure(go.Bar(
        x=stages, y=[counts.get(s, 0) for s in stages], marker={"color": pal["series1"]},
        marker_cornerradius=4, hovertemplate="%{x}: %{y} task(s)<extra></extra>",
        text=[str(counts.get(s, 0)) if counts.get(s, 0) else "" for s in stages], textposition="outside",
        textfont={"color": pal["text2"]}, cliponaxis=False))
    _layout(fig, pal, height=260, legend=False)
    fig.update_yaxes(rangemode="tozero", dtick=1)
    return fig


def forecast_dumbbell(rows: list[TaskRow], now: datetime, mode: str | None, top: int = 25) -> go.Figure:
    """FR-11: planned vs forecast finish for critical-path and at-risk tasks (dumbbell).

    Two series (Planned, Forecast) on one time axis: legend + hover; the grey connector
    is the slip. "≥" marks a lower bound (blocked / unknown start upstream).
    """
    pal = palette(mode)
    picked = [r for r in rows if r.cannot_forecast is None and r.forecast_end and r.planned_end
              and (r.on_critical_path or r.at_risk)]
    picked = sorted(picked, key=lambda r: (not r.on_critical_path, r.forecast_end))[:top]
    labels = [f"{'◆ ' if r.on_critical_path else ''}{r.task_id}" for r in picked]
    fig = go.Figure()
    xs: list = []
    ys: list = []
    for r, label in zip(picked, labels, strict=True):
        xs += [r.planned_end, r.forecast_end, None]
        ys += [label, label, None]
    fig.add_scatter(x=xs, y=ys, mode="lines", line={"color": pal["grid"], "width": 2}, hoverinfo="skip",
                    showlegend=False)
    info = [[r.name, r.slip_min, "≥ " if r.forecast_lower_bound else "",
             "critical path" if r.on_critical_path else "at risk"] for r in picked]
    fig.add_scatter(x=[r.planned_end for r in picked], y=labels, mode="markers", name="Planned finish",
                    marker={"color": pal["series2"], "size": 9, "line": {"color": pal["surface"], "width": 2}},
                    customdata=info,
                    hovertemplate="%{y}: %{customdata[0]}<br>planned %{x|%d %b %H:%M}<extra></extra>")
    fig.add_scatter(x=[r.forecast_end for r in picked], y=labels, mode="markers", name="Forecast finish",
                    marker={"color": pal["series1"], "size": 10, "line": {"color": pal["surface"], "width": 2}},
                    customdata=info,
                    hovertemplate="%{y}: %{customdata[0]}<br>forecast %{customdata[2]}%{x|%d %b %H:%M}"
                                  "<br>slip %{customdata[1]} min · %{customdata[3]}<extra></extra>")
    fig.add_vline(x=now, line={"color": pal["now"], "width": 1, "dash": "dash"})
    fig.add_annotation(x=now, y=1, yref="paper", text="now", showarrow=False, yanchor="bottom",
                       font={"color": pal["text2"], "size": 11})
    _layout(fig, pal, height=max(180, 28 * len(picked) + 80))
    fig.update_yaxes(autorange="reversed", automargin=True, type="category")
    return fig
