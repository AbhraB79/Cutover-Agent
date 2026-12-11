"""The Test lab's UI -> agent request queue (Phase 11).

The UI only ENQUEUES (one control_requests row + one audit event); the agent EXECUTES pending
requests as the first step of its tick, under its lease.
WHY: the agent stays the only writer of runtime state, and a reset can never run in the middle
of a send. Each handler re-checks its own safety rules (mock providers, DRY_RUN, ...): the
row is untrusted input, so a forged or stale request is refused, never trusted.
Requests run while the agent is paused: they send nothing (pause -> reset -> resume works).

At most once: a request left 'running' (the agent stopped mid-way) is never re-run; the next
tick marks it 'failed' and the Cutover Manager decides (the backup taken first is the way back).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.agent.lease import current_holder
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import ControlRequest, record_event, to_naive_utc, utcnow_naive
from cutover.redact import safe_error

RESET_TEST, RELOAD_PLAN, SET_CUTOVER_START, DELETE_OLD_CYCLES = (
    "reset_test", "reload_plan", "set_cutover_start", "delete_old_cycles")
SHIFT_SCHEDULE = "shift_schedule"  # v0.28 Production Cutover (engine/schedule_shift.py)
KINDS = (RESET_TEST, RELOAD_PLAN, SET_CUTOVER_START, DELETE_OLD_CYCLES, SHIFT_SCHEDULE)
PENDING, RUNNING, DONE, FAILED, REFUSED = "pending", "running", "done", "failed", "refused"
MAX_PAYLOAD_BYTES = 10 * 1024 * 1024  # an uploaded plan; the sample is ~30 KB
INTERRUPTED = "the agent stopped while running this request; it is not re-run automatically"


class Refused(Exception):
    """A handler's safety refusal: recorded as 'refused' with this text as the reason."""


# A handler gets the request and returns a small JSON-able result (counts, backup names).
Handler = Callable[[Engine, Settings, Clock, ControlRequest], dict]


@dataclass(frozen=True)
class RequestView:
    id: int
    kind: str
    state: str
    requested_by: str
    requested_real_utc: datetime
    finished_real_utc: datetime | None
    result: dict
    params: dict


def enqueue(engine: Engine, *, kind: str, params: dict, requested_by: str, clock: Clock,
            payload: bytes | None = None, payload_name: str | None = None) -> int:
    """UI side: store one request and audit it. Returns the request id. Nothing else changes."""
    if kind not in KINDS:
        raise ValueError(f"unknown request kind {kind!r}")
    if payload is not None and len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"upload too large ({len(payload):,} bytes; max {MAX_PAYLOAD_BYTES:,})")
    with Session(engine) as s, s.begin():
        req = ControlRequest(kind=kind, params_json=json.dumps(params), payload=payload, payload_name=payload_name,
                             requested_by=requested_by, requested_real_utc=utcnow_naive(), state=PENDING)
        s.add(req)
        s.flush()
        record_event(s, actor=requested_by, event_type="control_requested", sim_utc=to_naive_utc(clock.now()),
                     entity_type="control_request", entity_id=str(req.id),
                     after={"kind": kind, "params": params, "upload": payload_name},  # never the bytes
                     reason=f"{kind} requested; the agent executes it")
        return req.id


def run_pending(engine: Engine, settings: Settings, clock: Clock, handlers: Mapping[str, Handler]) -> list[int]:
    """Agent side: fail interrupted requests, then run pending ones oldest first. Returns ids run."""
    _fail_interrupted(engine, clock)
    with Session(engine) as s:
        ids = list(s.scalars(select(ControlRequest.id).where(ControlRequest.state == PENDING)
                             .order_by(ControlRequest.id)))
    for rid in ids:
        _run_one(engine, settings, clock, handlers, rid)
    return ids


def _fail_interrupted(engine: Engine, clock: Clock) -> None:
    with Session(engine) as s, s.begin():
        for req in s.scalars(select(ControlRequest).where(ControlRequest.state == RUNNING)):
            _finish(s, req, FAILED, {"error": INTERRUPTED}, clock)


def _run_one(engine, settings, clock, handlers, rid: int) -> None:  # noqa: ANN001
    with Session(engine, expire_on_commit=False) as s, s.begin():  # claim it (committed before running)
        req = s.get(ControlRequest, rid)
        if req is None or req.state != PENDING:
            return
        req.state, req.started_real_utc = RUNNING, utcnow_naive()
    handler = handlers.get(req.kind)
    try:
        if handler is None:
            raise Refused(f"'{req.kind}' is not available in this agent version")
        state, result = DONE, handler(engine, settings, clock, req) or {}
    except Refused as exc:
        state, result = REFUSED, {"reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - record it; the agent loop must survive
        state, result = FAILED, {"error": safe_error(exc)}
    with Session(engine) as s, s.begin():
        _finish(s, s.get(ControlRequest, rid), state, result, clock)


def _finish(s: Session, req: ControlRequest, state: str, result: dict, clock: Clock) -> None:
    req.state, req.finished_real_utc, req.result_json = state, utcnow_naive(), json.dumps(result, default=str)
    req.payload = None  # the upload is not kept once handled (it was backed up / imported, or refused)
    record_event(s, actor=f"agent (requested by {req.requested_by})", event_type=f"control_request_{state}",
                 sim_utc=to_naive_utc(clock.now()), entity_type="control_request", entity_id=str(req.id),
                 after={"kind": req.kind, **result}, reason=result.get("reason") or result.get("error"))


def request_views(engine: Engine, limit: int = 20) -> list[RequestView]:
    """Latest requests for the Test lab page (newest first)."""
    with Session(engine) as s:
        rows = s.scalars(select(ControlRequest).order_by(ControlRequest.id.desc()).limit(limit)).all()
        return [RequestView(r.id, r.kind, r.state, r.requested_by, r.requested_real_utc, r.finished_real_utc,
                            json.loads(r.result_json or "{}"), _params(r.params_json)) for r in rows]


def _params(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def pending_deletions(engine: Engine) -> set[int] | str:
    """Old cycles with a delete request not yet run ("all" if one covers every old cycle): the
    Simulated Inbox / Teams pages show "deletion requested" instead of a second button."""
    out: set[int] = set()
    with Session(engine) as s:
        for raw in s.scalars(select(ControlRequest.params_json).where(
                ControlRequest.kind == DELETE_OLD_CYCLES, ControlRequest.state.in_((PENDING, RUNNING)))):
            cycles = _params(raw).get("cycles")
            if cycles == "all":
                return "all"
            if isinstance(cycles, list):
                out.update(c for c in cycles if isinstance(c, int))
    return out


def agent_running(engine: Engine) -> bool:
    """True when an agent holds a live lease (it will pick requests up within one poll interval).
    False: the Test lab says 'waiting for the agent: start it with docker compose start agent'."""
    return current_holder(engine)[2]
