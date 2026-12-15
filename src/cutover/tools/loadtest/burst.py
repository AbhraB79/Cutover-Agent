"""Reply bursts through the mock adapters only (the same paths as the Simulated Inbox / Teams pages)."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_mock import simulate_chat_reply
from cutover.adapters.mail_mock import simulate_reply
from cutover.clock import Clock
from cutover.db import MockChat, Task, current_cycle_id
from cutover.engine.status import READY_NOTIFIED
from cutover.tools.loadtest.fake_llm import BODIES

DEFAULT_MIX = "COMPLETED=1"


@dataclass(frozen=True)
class Injected:
    message_id: str
    task_id: str | None
    intent: str
    channel: str  # email | teams


def parse_mix(text: str) -> dict[str, float]:
    """'COMPLETED=0.7,BLOCKED=0.3' -> {intent: weight}; weights are normalised, intents must be known."""
    mix: dict[str, float] = {}
    for part in (text or DEFAULT_MIX).split(","):
        name, _, value = part.strip().partition("=")
        name = name.strip().upper()
        if name not in BODIES:
            raise ValueError(f"unknown intent {name!r}; use {', '.join(BODIES)}")
        weight = float(value or 1)
        if weight < 0:
            raise ValueError("weights must be >= 0")
        mix[name] = mix.get(name, 0.0) + weight
    total = sum(mix.values())
    if total <= 0:
        raise ValueError("the mix needs at least one positive weight")
    return {k: v / total for k, v in mix.items()}


def allocate(n: int, mix: dict[str, float], rng: random.Random) -> list[str]:
    """Exactly n intents in the mix's proportions (largest remainder), shuffled by the seed."""
    raw = {k: n * w for k, w in mix.items()}
    counts = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: raw[k] - counts[k], reverse=True)[:n - sum(counts.values())]:
        counts[k] += 1
    out = [k for k, c in counts.items() for _ in range(c)]
    rng.shuffle(out)
    return out


def inject_email(engine: Engine, clock: Clock, n: int, mix: dict[str, float], seed: int = 0) -> tuple[list[Injected], int]:
    """One reply from the primary assignee of each of the first n tasks in Ready - Notified (task ID order).
    Returns (injected, eligible task count)."""
    with Session(engine) as s:
        targets = list(s.execute(select(Task.task_id, Task.primary_email).where(
            Task.status == READY_NOTIFIED, Task.removed.is_(False), Task.primary_email.is_not(None))
            .order_by(Task.task_id)))
    chosen = targets[:n]
    intents = allocate(len(chosen), mix, random.Random(seed))
    out = []
    for (tid, email), intent in zip(chosen, intents, strict=True):
        msg = simulate_reply(engine, clock, tid, email, BODIES[intent])
        out.append(Injected(msg.message_id, tid, intent, "email"))
    return out, len(targets)


def inject_teams(engine: Engine, clock: Clock, n: int, mix: dict[str, float], seed: int = 0) -> tuple[list[Injected], int]:
    """One post by the first member of each of the first n mock chats the agent opened in this test cycle.
    Chats exist only for tasks the agent found overdue (FR-14), so the eligible count can be small."""
    with Session(engine) as s:
        chats = list(s.scalars(select(MockChat).where(MockChat.cycle_id == current_cycle_id(s))
                               .order_by(MockChat.chat_id)))
        targets = [(c.chat_id, c.task_id, (json.loads(c.members_json or "[]") or [None])[0]) for c in chats]
    targets = [t for t in targets if t[2]]
    chosen = targets[:n]
    intents = allocate(len(chosen), mix, random.Random(seed + 1))
    out = []
    for (chat_id, tid, sender), intent in zip(chosen, intents, strict=True):
        mid = simulate_chat_reply(engine, clock, chat_id, sender, BODIES[intent])
        out.append(Injected(mid, tid, intent, "teams"))
    return out, len(targets)
