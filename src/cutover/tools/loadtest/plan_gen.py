"""Synthetic cutover plan in the real column layout, deterministic by seed.

Shape (all counts exact, so tests can check them):
- tasks are spread round-robin over `streams`; inside a stream they form `lanes` parallel chains
  (task k waits on task k - lanes of the same stream), so chain depth ~ tasks / streams / lanes;
- fan-out: every `fanout_every`-th task of a stream is a hub that the next `fanout_size` tasks also wait on;
- cross-links: every `cross_every`-th task (plan order) also waits on the latest task of the previous stream;
- `independent` share of tasks (chosen by seed) has no predecessors at all (they are ready at once);
- optional Auto summary parents, each with `summary_children` consecutive tasks as children.
No dates: like the real plan, the schedule is derived from CUTOVER_START (CLAUDE.md "Plan facts").
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

BASE_HEADERS = [
    "Row #", "Task ID", "Task Name", "System Details", "Cutover Phase", "Assigned To", "Backup",
    "Predecessors", "Start Date", "Start Time", "End Date", "End Time", "Duration", "Stream",
    "Status", "% Complete", "Comments", "Team", "Plan",
    "Primary Email", "Backup Email", "Support Team Email", "Critical (Y/N)",
]
SUMMARY_HEADERS = ["Parent Task ID", "Completion Mode"]
PHASES = ["Pre-Cutover", "Tech Cutover", "Data Load", "Validation", "Go-Live", "Hypercare"]
DURATIONS = ["0.5h", "1h", "2h"]
PEOPLE_DOMAIN = "loadtest.example.com"
CUTOVER_MANAGER = f"cutover.manager@{PEOPLE_DOMAIN}"


@dataclass(frozen=True)
class PlanSpec:
    tasks: int = 4000
    streams: int = 12
    lanes: int = 4
    fanout_every: int = 40
    fanout_size: int = 10
    cross_every: int = 100
    independent: float = 0.10
    people: int = 200
    summaries: int = 0
    summary_children: int = 5
    seed: int = 7

    def __post_init__(self) -> None:
        if self.tasks < 1 or self.streams < 1 or self.lanes < 1 or self.people < 2:
            raise ValueError("tasks, streams and lanes must be >= 1 and people >= 2")
        if not 0.0 <= self.independent <= 1.0:
            raise ValueError("independent must be between 0 and 1")
        if self.summaries * self.summary_children > self.tasks:
            raise ValueError("summaries x summary_children must not exceed tasks")


@dataclass
class PlanShape:
    """What was generated: the facts the tests and the report check against."""

    tasks: int  # every row with a Task ID (work tasks + summary parents)
    work_tasks: int
    summary_parents: int
    edges: int  # predecessor links
    independent: int  # work tasks without predecessors
    max_depth: int  # longest predecessor chain, in tasks
    people: list[str] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)


def person(i: int) -> str:
    return f"user{i:03d}@{PEOPLE_DOMAIN}"


def generate(spec: PlanSpec) -> tuple[list[str], list[dict], PlanShape]:
    """(headers, rows keyed by header, shape). Pure and deterministic for one spec."""
    rng = random.Random(spec.seed)
    people = [person(i) for i in range(spec.people)]
    streams = [f"Stream{i:02d}" for i in range(spec.streams)]
    per_stream = spec.tasks // spec.streams + 1
    no_preds = set(rng.sample(range(spec.tasks), round(spec.tasks * spec.independent)))
    by_stream: dict[str, list[str]] = {s: [] for s in streams}
    depth: dict[str, int] = {}
    rows: list[dict] = []
    edges = 0
    for i in range(spec.tasks):
        s = streams[i % spec.streams]
        lst = by_stream[s]
        k = len(lst)
        tid = f"LT{i:05d}"
        preds: list[str] = []
        if i not in no_preds:
            if k >= spec.lanes:
                preds.append(lst[k - spec.lanes])
            hub = (k // spec.fanout_every) * spec.fanout_every
            if 0 < k - hub <= spec.fanout_size:
                preds.append(lst[hub])
            if spec.cross_every and i % spec.cross_every == spec.cross_every - 1:
                other = by_stream[streams[(i - 1) % spec.streams]]
                if other:
                    preds.append(other[-1])
        preds = list(dict.fromkeys(preds))
        edges += len(preds)
        depth[tid] = 1 + max((depth[p] for p in preds), default=0)
        primary, backup = rng.sample(people, 2)
        rows.append({
            "Row #": i + 1, "Task ID": tid, "Task Name": f"Load test task {i} ({s})",
            "System Details": f"S4P{i % 7}", "Cutover Phase": PHASES[min(len(PHASES) - 1, k * len(PHASES) // per_stream)],
            "Assigned To": f"Person {people.index(primary):03d}", "Backup": f"Person {people.index(backup):03d}",
            "Predecessors": ",".join(preds) or None, "Duration": rng.choice(DURATIONS), "Stream": s,
            "Status": "Not Started", "% Complete": 0, "Team": f"Team{i % 20:02d}", "Plan": "Load test",
            "Primary Email": primary, "Backup Email": backup, "Critical (Y/N)": "Y" if i % 25 == 0 else "N",
        })
        lst.append(tid)

    headers = list(BASE_HEADERS)
    parents: list[dict] = []
    if spec.summaries:
        headers += SUMMARY_HEADERS
        for p in range(spec.summaries):
            pid = f"LTS{p:04d}"
            parents.append({"Task ID": pid, "Task Name": f"Load test summary {p}", "System Details": "S4",
                            "Cutover Phase": PHASES[0], "Stream": streams[p % spec.streams], "Status": "Not Started",
                            "Completion Mode": "Auto", "Plan": "Load test"})
            for c in range(spec.summary_children):
                rows[p * spec.summary_children + c]["Parent Task ID"] = pid
    all_rows = parents + rows
    for n, r in enumerate(all_rows, start=1):
        r["Row #"] = n
    shape = PlanShape(tasks=len(all_rows), work_tasks=spec.tasks, summary_parents=len(parents), edges=edges,
                      independent=sum(1 for r in rows if not r["Predecessors"]),
                      max_depth=max(depth.values()), people=people, task_ids=[r["Task ID"] for r in all_rows])
    return headers, all_rows, shape


def write_plan(path: Path, spec: PlanSpec) -> PlanShape:
    """Write the workbook (task sheet + People sheet with every person and the Cutover Manager)."""
    headers, rows, shape = generate(spec)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plan"
    ws.append(headers)
    for r in rows:
        ws.append([r.get(h) for h in headers])
    ps = wb.create_sheet("People")
    ps.append(["email", "name", "manager_email", "level", "role", "stream"])
    ps.append([CUTOVER_MANAGER, "Cutover Manager", None, None, "Cutover Manager", None])
    for i, p in enumerate(shape.people):
        ps.append([p, f"Person {i:03d}", CUTOVER_MANAGER, None, None, None])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return shape
