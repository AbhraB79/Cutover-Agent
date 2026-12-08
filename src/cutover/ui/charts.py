"""Plotly figures for the dashboard (FR-13). Pure builders: rows in, figure out.

Light mode (the configured theme) takes every colour from ui/theme.py, the palette shared
with .streamlit/config.toml and validated in tests/test_theme.py: status fills alternate
dark / light along the stack order, so neighbours stay apart for colour-blind viewers, and the
count printed on each segment uses that fill's ink (white or near-black, >= 4.5:1).
Identity is never colour alone: legend names carry an icon, Held by pause and Blocked are hatched,
hover + counts on every bar, and every chart has a table view next to it on the page.

The dark palette is the Phase 8 fallback for a viewer who switches Streamlit to dark mode
(the configured theme is light); its fills all use white ink.
"""

from __future__ import annotations

from datetime import datetime

import plotly.graph_objects as go

from cutover.engine.queries import GROUP_LABEL, GROUPS, TaskRow
from cutover.ui import theme

PALETTES = {
    "light": {**theme.STATUS_FILL, "series1": theme.SERIES_1, "series2": theme.SERIES_2,
              "text2": theme.TEXT_SECONDARY, "grid": theme.GRID, "surface": theme.BACKGROUND, "now": "#6b7280",
              "ink": dict(theme.STATUS_INK)},
    "dark": {"completed": "#0aac23", "ready_notified": "#338ced", "unassigned": "#e24d8b", "waiting": "#9887ef",
             "held": "#f18a59", "blocked": "#dc3c3d", "series1": "#338ced", "series2": "#e76624",
             "text2": "#9c9c9c", "grid": "#383838", "surface": "#191919", "now": "#666666",
             "ink": dict.fromkeys(GROUPS, "#ffffff")},
}


def palette(mode: str | None) -> dict:
    return PALETTES["dark" if mode == "dark" else "light"]


def legend_name(group: str) -> str:
    """'✖ Blocked': an icon next to the word, so the legend does not depend on colour."""
    return f"{theme.STATUS_ICON[group]} {GROUP_LABEL[group]}"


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
        marker = {"color": pal[g], "line": {"color": pal["surface"], "width": 2}}
        if g in theme.STATUS_PATTERN:  # hatch: On hold / Blocked readable without colour
            marker["pattern"] = {"shape": theme.STATUS_PATTERN[g], "fgcolor": pal["ink"][g], "fgopacity": 0.35,
                                 "size": 8, "solidity": 0.15}
        fig.add_bar(
            y=cats, x=[100 * c / t if t else 0 for c, t in zip(counts, totals, strict=True)], orientation="h",
            name=legend_name(g), legendgroup=g, marker=marker,
            customdata=list(zip(counts, totals, strict=True)),
            # the count on each segment (blank for 0), in the ink chosen for that fill (>= 4.5:1)
            text=[str(c) if c else "" for c in counts], textposition="inside", insidetextanchor="middle",
            textfont={"color": pal["ink"][g], "size": 12}, constraintext="none",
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


# --- Phase 12: chat charts (values come from a stored tool result, never from the model) ----------


def chat_chart(spec: dict, mode: str | None) -> go.Figure:
    """bar / pie / line from engine.chat ToolBox._chart specs: {"chart_type", "title", "series": [{name, x, y}]}.

    Every value is printed on the chart (and a table view sits next to it on the page), so the
    figure never depends on colour alone."""
    pal = palette(mode)
    colours = theme.CHART_CATEGORICAL
    fig = go.Figure()
    kind = spec["chart_type"]
    if kind == "pie":
        s = spec["series"][0]
        fig.add_pie(labels=s["x"], values=s["y"], sort=False, textinfo="label+value",
                    marker={"colors": [colours[i % len(colours)] for i in range(len(s["x"]))],
                            "line": {"color": pal["surface"], "width": 2}},
                    hovertemplate="%{label}: %{value}<extra></extra>")
        _layout(fig, pal, height=320, legend=True)
    elif kind == "bar":
        s = spec["series"][0]
        fig.add_bar(x=s["x"], y=s["y"], marker={"color": pal["series1"]}, text=[str(v) for v in s["y"]],
                    textposition="outside", hovertemplate="%{x}: %{y}<extra></extra>", name=s["name"])
        _layout(fig, pal, height=320, legend=False)
        fig.update_yaxes(rangemode="tozero")
    else:  # line
        for i, s in enumerate(spec["series"]):
            fig.add_scatter(x=s["x"], y=s["y"], mode="lines+markers", name=s["name"], line_shape="hv",
                            line={"color": colours[i % len(colours)], "width": 2},
                            hovertemplate=f"{s['name']}: %{{y}} at %{{x}}<extra></extra>")
        _layout(fig, pal, height=320)
        fig.update_yaxes(rangemode="tozero")
    fig.update_layout(title={"text": spec["title"], "font": {"size": 14, "color": pal["text2"]}, "x": 0},
                      margin={"l": 8, "r": 8, "t": 40, "b": 8})
    return fig


def chat_chart_table(spec: dict) -> list[dict]:
    """The same numbers as a table (one row per label; one column per series)."""
    xs = list(dict.fromkeys(x for s in spec["series"] for x in s["x"]))
    by = {s["name"]: dict(zip(s["x"], s["y"], strict=True)) for s in spec["series"]}
    return [{"": x, **{name: vals.get(x, "") for name, vals in by.items()}} for x in xs]
