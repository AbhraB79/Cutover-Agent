"""Scenarios: build a throwaway environment, drive the agent's own tick(), measure.

Safety (golden rule 6): mock mail and mock chat only, DRY_RUN on, a fake classifier, a fresh SQLite file in the
work directory. The work directory must not be under /data or inside the source tree, and a real provider in
the environment is refused. Nothing here changes product behaviour: it calls tick(), handlers.run_now() and
snapshot() exactly as the agent and the UI do, on its own database.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from queue import Empty
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

import cutover
from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import make_plan_source
from cutover.config import Settings
from cutover.db import Task, init_db, make_engine
from cutover.engine.access import Principal, Role
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.queries import snapshot
from cutover.tools.loadtest import measure
from cutover.tools.loadtest.burst import inject_email, inject_teams, parse_mix
from cutover.tools.loadtest.fake_llm import CountingLLM, DelayModel, make_llm
from cutover.tools.loadtest.plan_gen import CUTOVER_MANAGER, PlanShape, PlanSpec, write_plan

TIMEZONE = "Europe/Berlin"
TZ = ZoneInfo(TIMEZONE)
CUTOVER_START = datetime(2026, 12, 5, 8, 0, tzinfo=TZ)
FORBIDDEN_ROOTS = (Path("/data"),)
SOURCE_ROOT = Path(cutover.__file__).resolve().parents[1]  # .../src
ACTOR_BUTTON = "loadtest:ui_button"


class RefusedError(ValueError):
    """The harness refuses to run (unsafe work directory or a real provider configured)."""


def check_safe(work: Path) -> Path:
    work = work.resolve()
    for root in (*FORBIDDEN_ROOTS, SOURCE_ROOT):
        if work == root or root in work.parents:
            raise RefusedError(f"work directory {work} is under {root}: use a scratch directory such as /tmp/...")
    for var in ("MAIL_PROVIDER", "CHAT_PROVIDER"):
        value = os.environ.get(var, "mock").strip().lower()
        if value and value != "mock":
            raise RefusedError(f"{var}={value} in the environment: the load harness runs with mock providers only")
    return work


class HarnessClock:
    """A Clock the runner moves explicitly (one poll interval per tick)."""

    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def now(self) -> datetime:
        return self.dt

    def advance(self, seconds: float) -> None:
        self.dt += timedelta(seconds=seconds)


@dataclass(frozen=True)
class Options:
    llm_mode: str = "sdk"
    llm_delay: float = 0.0
    llm_p95: float = 0.0
    llm_error_rate: float = 0.0
    llm_timeout_rate: float = 0.0
    llm_timeout_s: float = 30.0
    llm_max_retries: int = 3
    writeback: bool = True  # local plan write-back on every status change, as the agent does with a local plan
    poll_seconds: int = 30
    seed: int = 7


@dataclass
class Env:
    work: Path
    settings_kwargs: dict
    settings: Settings
    engine: Engine
    clock: HarnessClock
    shape: PlanShape
    opts: Options
    import_s: float
    db: measure.DbStats = field(default_factory=measure.DbStats)
    steps: measure.StepTimes = field(default_factory=measure.StepTimes)
    loop: int = 0

    def plan_source(self):  # noqa: ANN201
        return make_plan_source(self.settings) if self.opts.writeback else None

    def llm(self, seed_offset: int = 0) -> CountingLLM:
        return make_llm(self.opts.llm_mode, self.settings, DelayModel(self.opts.llm_delay, self.opts.llm_p95),
                        error_rate=self.opts.llm_error_rate, timeout_rate=self.opts.llm_timeout_rate,
                        seed=self.opts.seed + seed_offset)


def settings_kwargs(work: Path, shape: PlanShape, opts: Options) -> dict:
    return {
        "database_url": f"sqlite:///{work / 'loadtest.db'}", "plan_path": str(work / "plan.xlsx"),
        "mail_provider": "mock", "chat_provider": "mock", "dry_run": True,
        "allowlist_emails": ",".join([*shape.people, CUTOVER_MANAGER]), "cutover_manager_email": CUTOVER_MANAGER,
        "cutover_start": CUTOVER_START.isoformat(), "timezone": TIMEZONE, "poll_interval_seconds": opts.poll_seconds,
        "llm_timeout_seconds": opts.llm_timeout_s, "llm_max_retries": opts.llm_max_retries,
    }


def build_env(work: Path, spec: PlanSpec, opts: Options) -> Env:
    """Fresh work dir content: plan, database, import, and the plan watcher's baseline (so a tick never
    re-imports the plan just because the watcher has not seen it yet)."""
    work = check_safe(work)
    work.mkdir(parents=True, exist_ok=True)
    for name in ("loadtest.db", "loadtest.db-wal", "loadtest.db-shm", "plan.xlsx"):
        (work / name).unlink(missing_ok=True)
    shape = write_plan(work / "plan.xlsx", spec)
    kwargs = settings_kwargs(work, shape, opts)
    settings = Settings(**kwargs)
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = HarnessClock(CUTOVER_START + timedelta(minutes=5))
    t0 = time.perf_counter()
    report = run_import(engine, make_plan_source(settings), settings, clock, actor="loadtest")
    import_s = time.perf_counter() - t0
    if not report.ok:
        raise RuntimeError(f"generated plan did not import: {report.fatal or report.errors[:3]}")
    check_plan_file(engine, settings, clock, work / "plan.xlsx", now_real=time.time() + 3600)
    env = Env(work, kwargs, settings, engine, clock, shape, opts, import_s)
    env.db.attach(engine)
    return env


def tick(env: Env, llm: CountingLLM) -> float:
    """One agent tick (cutover.agent.main.tick), timed per step."""
    from cutover.agent.main import tick as agent_tick

    env.clock.advance(env.opts.poll_seconds)
    env.loop += 1
    mail, chat = MockMailProvider(env.engine, env.clock), MockChatProvider(env.engine, env.clock)
    t0 = time.perf_counter()
    with env.steps.patched():
        agent_tick(env.engine, env.clock, env.settings, env.loop, mail, llm, env.plan_source(), chat)
    return time.perf_counter() - t0


def warm_up(env: Env, llm: CountingLLM, max_ticks: int = 20) -> dict:
    """Tick until a tick sends no new ready email (the first wave is out). Returns the first tick's facts."""
    first: dict = {}
    for n in range(max_ticks):
        before = measure.ready_emails_sent(env.engine)
        secs = tick(env, llm)
        sent = measure.ready_emails_sent(env.engine) - before
        if n == 0:
            notify = env.steps.last("notify_ready")
            first = {"first_tick_s": round(secs, 3), "ready_emails": sent, "notify_step_s": round(notify, 3),
                     "ready_emails_per_min": round(sent / notify * 60, 1) if notify > 0 else None}
        if sent == 0:
            break
    return first


def _snapshot_times(env: Env) -> dict:
    with Session(env.engine) as s:
        someone = s.scalar(select(Task.primary_email).where(Task.primary_email.is_not(None)).order_by(Task.task_id))
    out = {}
    for key, who in (("snapshot_cm_s", Principal(Role.CUTOVER_MANAGER)),
                     ("snapshot_assignee_s", Principal(Role.ASSIGNEE, email=someone))):
        with Session(env.engine) as s:
            t0 = time.perf_counter()
            snapshot(s, who, env.clock.now(), env.settings)
            out[key] = round(time.perf_counter() - t0, 3)
    return out


def _common(env: Env) -> dict:
    return {"tasks": env.shape.tasks, "import_s": round(env.import_s, 3), **env.db.as_dict(),
            "step_failures": sum(env.steps.failures.values())}


# --- scenarios ------------------------------------------------------------------------------------------------


def scenario_idle(env: Env, *, ticks: int = 5) -> dict:
    llm = env.llm()
    warm_up(env, llm)
    times = [tick(env, llm) for _ in range(ticks)]
    return {**_common(env), "idle_tick_s": round(statistics.median(times), 3),
            "idle_tick_max_s": round(max(times), 3), **_snapshot_times(env), "steps": env.steps.summary()}


def scenario_ready_wave(env: Env) -> dict:
    first = warm_up(env, env.llm(), max_ticks=1)
    return {**_common(env), **first, "steps": env.steps.summary()}


def scenario_burst(env: Env, *, replies: int, mix: str = "COMPLETED=1", teams: int = 0,
                   max_minutes: float = 60.0) -> dict:
    llm = env.llm()
    warm_up(env, llm)
    env.steps = measure.StepTimes()  # measure the burst only
    sent_before = measure.ready_emails_sent(env.engine)
    injected, eligible = inject_email(env.engine, env.clock, replies, parse_mix(mix), env.opts.seed)
    chats: list = []
    if teams:
        chats, _ = inject_teams(env.engine, env.clock, teams, parse_mix(mix), env.opts.seed)
    ids = [i.message_id for i in injected + chats]
    t0, ticks, longest = time.perf_counter(), 0, 0.0
    deadline = t0 + max_minutes * 60
    while measure.pending_replies(env.engine) and time.perf_counter() < deadline:
        longest = max(longest, tick(env, llm))
        ticks += 1
    clear_s = time.perf_counter() - t0
    reply_steps = env.steps.total("replies") + env.steps.total("chat_replies")
    n = max(len(ids), 1)
    return {
        **_common(env), "replies": len(ids), "eligible_tasks": eligible, "teams_replies": len(chats),
        "queue_clear_s": round(clear_s, 3), "ticks": ticks, "max_tick_s": round(longest, 3),
        "overhead_per_reply_s": round((reply_steps - llm.stats.model_seconds) / n, 4),
        "model_calls_per_reply": round(llm.stats.calls / n, 3), "model": llm.stats.as_dict(),
        "ready_emails_after_replies": measure.ready_emails_sent(env.engine) - sent_before,
        **measure.integrity(env.engine, ids), "steps": env.steps.summary(),
    }


def _button_process(kwargs: dict, opts: dict, now_iso: str, queue) -> None:  # noqa: ANN001
    """The UI 'Process replies now' button, in its own process with its own engine (handlers.run_now).
    Always answers on the queue, so a crash in the child is reported instead of hidden."""
    try:
        _button(kwargs, opts, now_iso, queue)
    except BaseException as exc:  # noqa: BLE001 - report every failure of the child to the parent
        queue.put({"button_error": f"{type(exc).__name__}: {str(exc)[:300]}"})


def _button(kwargs: dict, opts: dict, now_iso: str, queue) -> None:  # noqa: ANN001
    import logging

    from cutover.engine import handlers

    logging.getLogger("cutover").setLevel(logging.ERROR)
    o = Options(**opts)
    settings = Settings(**kwargs)
    engine = make_engine(settings.database_url)
    clock = HarnessClock(datetime.fromisoformat(now_iso))
    llm = make_llm(o.llm_mode, settings, DelayModel(o.llm_delay, o.llm_p95), error_rate=o.llm_error_rate,
                   timeout_rate=o.llm_timeout_rate, seed=o.seed + 1)
    db = measure.DbStats()
    db.attach(engine)
    t0 = time.perf_counter()
    error = None
    try:
        handlers.run_now(engine, MockMailProvider(engine, clock), llm, settings, clock,
                         make_plan_source(settings) if o.writeback else None, actor=ACTOR_BUTTON)
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        error = type(exc).__name__
    queue.put({"button_response_s": round(time.perf_counter() - t0, 3), "button_model_calls": llm.stats.calls,
               "button_error": error, "button_db_locked": db.locked_errors})
    engine.dispose()


def scenario_race(env: Env, *, replies: int) -> dict:
    """The agent tick and the UI button process the same burst at the same time."""
    llm = env.llm()
    warm_up(env, llm)
    agent_calls_before = llm.stats.calls
    injected, _ = inject_email(env.engine, env.clock, replies, parse_mix("COMPLETED=1"), env.opts.seed)
    ids = [i.message_id for i in injected]
    env.clock.advance(env.opts.poll_seconds)
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    proc = ctx.Process(target=_button_process,
                       args=(env.settings_kwargs, asdict(env.opts), env.clock.now().isoformat(), queue))
    proc.start()
    t0 = time.perf_counter()
    tick(env, llm)
    agent_s = time.perf_counter() - t0
    button = None
    while button is None:  # read before join: a child with queued data waits for its reader
        try:
            button = queue.get(timeout=1)
        except Empty:
            if not proc.is_alive():
                try:
                    button = queue.get(timeout=1)
                except Empty:
                    button = {"button_error": f"button process exited with code {proc.exitcode} and no result"}
    proc.join(timeout=60)
    agent_calls = llm.stats.calls - agent_calls_before
    total_calls = agent_calls + button.get("button_model_calls", 0)
    n = max(len(ids), 1)
    out = {**_common(env), "replies": len(ids), "agent_s": round(agent_s, 3), "agent_model_calls": agent_calls,
           **button, "model_calls_per_reply": round(total_calls / n, 3), **measure.integrity(env.engine, ids)}
    out["db_locked"] += button.get("button_db_locked", 0)
    return out


SCENARIOS = {"idle": scenario_idle, "ready-wave": scenario_ready_wave, "burst": scenario_burst, "race": scenario_race}


def run(name: str, work: Path, spec: PlanSpec, opts: Options, *, repeat: int = 1, **params) -> dict:
    """Run one scenario `repeat` times, each in a fresh environment; median of every numeric metric."""
    runs = []
    for i in range(repeat):
        env = build_env(Path(work) / f"{name}-{i + 1}", spec, opts)
        try:
            runs.append(SCENARIOS[name](env, **params))
        finally:
            env.engine.dispose()
    return {"runs_count": len(runs), "median": median_of(runs), "runs": runs}


def median_of(runs: list[dict]) -> dict:
    out: dict = {}
    for key in runs[0]:
        values = [r.get(key) for r in runs]
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            out[key] = round(statistics.median(values), 4)
        elif len(runs) == 1:
            out[key] = values[0]
    return out
