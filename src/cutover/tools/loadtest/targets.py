"""PASS/FAIL targets (all 'at most'). Defaults = the targets proposed in the v0.31 plan; override with --targets."""

from __future__ import annotations

import json
from pathlib import Path

DEFAULT_TARGETS: dict[str, float] = {
    "queue_clear_s": 300.0,
    "overhead_per_reply_s": 0.05,
    "model_calls_per_reply": 1.0,
    "idle_tick_s": 2.0,
    "snapshot_cm_s": 0.5,
    "snapshot_assignee_s": 0.5,
    "lost": 0,
    "duplicates": 0,
    "button_response_s": 1.0,
}


def load_targets(path: str | None) -> dict[str, float]:
    targets = dict(DEFAULT_TARGETS)
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        unknown = set(data) - set(DEFAULT_TARGETS)
        if unknown:
            raise ValueError(f"unknown target(s): {', '.join(sorted(unknown))}")
        targets.update({k: float(v) for k, v in data.items()})
    return targets


def check(results: dict, targets: dict[str, float]) -> list[dict]:
    """One row per (scenario, metric) that has a target and a value."""
    out = []
    for scenario, res in results.items():
        for metric, limit in targets.items():
            value = res["median"].get(metric)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out.append({"scenario": scenario, "metric": metric, "value": value, "target": limit,
                            "pass": value <= limit})
    return out
