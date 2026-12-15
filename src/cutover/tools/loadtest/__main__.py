"""Command line: python -m cutover.tools.loadtest <scenario> [options]   (see docs/LOADTEST.md)

Scenarios: idle | ready-wave | burst | race | all (all = idle, ready-wave, race with --repeat, then burst once).
Prints a table, writes JSON with --out, and with --check exits 1 if any target fails.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from cutover.tools.loadtest import runner
from cutover.tools.loadtest.measure import render_table
from cutover.tools.loadtest.plan_gen import PlanSpec
from cutover.tools.loadtest.targets import check, load_targets


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m cutover.tools.loadtest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", choices=[*runner.SCENARIOS, "all"])
    ap.add_argument("--work", default="./loadtest-work", help="scratch directory (never /data or the source tree)")
    ap.add_argument("--out", help="write the JSON result here")
    ap.add_argument("--repeat", type=int, default=1, help="runs per scenario (median); 'all' runs burst once")
    ap.add_argument("--check", action="store_true", help="PASS/FAIL against targets; exit 1 on any FAIL")
    ap.add_argument("--targets", help="JSON file overriding default targets")
    ap.add_argument("--commit", default="unknown", help="git commit to record (the container has no .git)")
    ap.add_argument("--image", default="unknown", help="image id to record")
    ap.add_argument("--verbose", action="store_true", help="show the agent's own warnings")
    g = ap.add_argument_group("plan")
    g.add_argument("--tasks", type=int, default=4000)
    g.add_argument("--streams", type=int, default=12)
    g.add_argument("--lanes", type=int, default=4)
    g.add_argument("--fanout-every", type=int, default=40)
    g.add_argument("--fanout-size", type=int, default=10)
    g.add_argument("--cross-every", type=int, default=100)
    g.add_argument("--independent", type=float, default=0.10)
    g.add_argument("--people", type=int, default=200)
    g.add_argument("--summaries", type=int, default=0)
    g.add_argument("--summary-children", type=int, default=5)
    g.add_argument("--seed", type=int, default=7)
    g = ap.add_argument_group("replies and model")
    g.add_argument("--replies", type=int, default=300)
    g.add_argument("--race-replies", type=int, default=40, help="replies for the race scenario")
    g.add_argument("--mix", default="COMPLETED=1", help="e.g. COMPLETED=0.7,BLOCKED=0.1,PROGRESS_UPDATE=0.1,UNCLEAR=0.1")
    g.add_argument("--teams", type=int, default=0, help="Teams replies (only where the agent opened a chat)")
    g.add_argument("--llm-mode", choices=["sdk", "simple"], default="sdk")
    g.add_argument("--llm-delay", type=float, default=3.0, help="mean model delay (s)")
    g.add_argument("--llm-p95", type=float, default=0.0, help="p95 delay (s); <= mean = constant delay")
    g.add_argument("--race-llm-delay", type=float, default=1.0)
    g.add_argument("--llm-error-rate", type=float, default=0.0)
    g.add_argument("--llm-timeout-rate", type=float, default=0.0)
    g.add_argument("--llm-timeout-s", type=float, default=30.0)
    g.add_argument("--idle-ticks", type=int, default=5)
    g.add_argument("--max-minutes", type=float, default=60.0)
    g.add_argument("--no-writeback", action="store_true", help="no local plan write-back per status change")
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    log = logging.getLogger("cutover")
    level = log.level
    if not a.verbose:
        log.setLevel(logging.ERROR)  # the agent's own warnings (e.g. forecast slip) would flood the table
    try:
        return _main(a)
    finally:
        log.setLevel(level)  # a caller (tests) keeps its logging as it was


def _main(a: argparse.Namespace) -> int:
    spec = PlanSpec(tasks=a.tasks, streams=a.streams, lanes=a.lanes, fanout_every=a.fanout_every,
                    fanout_size=a.fanout_size, cross_every=a.cross_every, independent=a.independent, people=a.people,
                    summaries=a.summaries, summary_children=a.summary_children, seed=a.seed)
    base = dict(llm_mode=a.llm_mode, llm_delay=a.llm_delay, llm_p95=a.llm_p95, llm_error_rate=a.llm_error_rate,
                llm_timeout_rate=a.llm_timeout_rate, llm_timeout_s=a.llm_timeout_s, writeback=not a.no_writeback,
                seed=a.seed)
    opts = runner.Options(**base)
    race_opts = runner.Options(**{**base, "llm_delay": a.race_llm_delay, "llm_p95": 0.0})
    plan = {"idle": (opts, {"ticks": a.idle_ticks}, a.repeat), "ready-wave": (opts, {}, a.repeat),
            "race": (race_opts, {"replies": a.race_replies}, a.repeat),
            "burst": (opts, {"replies": a.replies, "mix": a.mix, "teams": a.teams, "max_minutes": a.max_minutes},
                      1 if a.scenario == "all" else a.repeat)}
    names = ["idle", "ready-wave", "race", "burst"] if a.scenario == "all" else [a.scenario]
    started = datetime.now(UTC)
    results = {}
    try:
        for name in names:
            o, params, repeat = plan[name]
            print(f"running {name} x{repeat} ...", file=sys.stderr, flush=True)
            results[name] = runner.run(name, Path(a.work), spec, o, repeat=repeat, **params)
    except runner.RefusedError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    checks = check(results, load_targets(a.targets)) if a.check else []
    doc = {"meta": {"started_utc": started.isoformat(timespec="seconds"),
                    "finished_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                    "commit": a.commit, "image": a.image, "args": vars(a),
                    "plan": spec.__dict__, "options": opts.__dict__, "race_options": race_opts.__dict__},
           "scenarios": results, "checks": checks}
    if a.out:
        Path(a.out).write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    print(render_table(results, checks))
    return 1 if any(not c["pass"] for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
