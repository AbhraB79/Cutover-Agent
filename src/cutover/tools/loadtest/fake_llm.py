"""Fake classifier for load tests. Never touches the network.

Two modes:
- "sdk" (default): a stub Anthropic SDK client handed to the REAL AnthropicLLMClient (adapters/llm.py accepts
  an injected client), so the real retry / backoff / error-to-hold path is what gets measured. The stub sleeps a
  sampled delay; at error_rate it raises a retryable HTTP 529, at timeout_rate it sleeps the configured timeout
  and raises a timeout (what the SDK would do), so 4 attempts + backoff really take their time.
- "simple": returns a ClassifierResult directly (exact, for unit tests).

Both read the intent from the reply body (the burst injector writes one fixed body per intent) and quote
evidence from that body, so the handler's evidence check passes exactly as for a real model.
"""

from __future__ import annotations

import math
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace

import anthropic

from cutover.adapters.llm import AnthropicLLMClient
from cutover.config import Settings
from cutover.engine.interpreter import ClassifierResult, ReplyClassification

try:  # anthropic 1.x is built on httpx2; older SDKs on httpx
    import httpx2 as _http
except ImportError:  # pragma: no cover - depends on the installed SDK
    import httpx as _http

_REQ = _http.Request("POST", "https://loadtest.invalid/v1/messages")  # never sent: only for exception objects

# One fixed body per intent (burst.py writes them); EVIDENCE is a substring the "model" quotes.
BODIES = {
    "COMPLETED": "Done, completed without errors.",
    "BLOCKED": "Blocked: the interface is not responding since 10:00.",
    "PROGRESS_UPDATE": "Working on it, about half way through.",
    "UNAVAILABLE": "I am out sick today, cannot do it.",
    "UNCLEAR": "See my earlier note about this.",
}
EVIDENCE = {
    "COMPLETED": "Done, completed without errors",
    "BLOCKED": "the interface is not responding",
    "PROGRESS_UPDATE": "Working on it",
    "UNAVAILABLE": "out sick today",
    "UNCLEAR": "See my earlier note",
}
_BODY_RE = re.compile(r"<body>\n(.*)\n</body>", re.DOTALL)


def intent_for(body: str) -> str:
    for intent, quote in EVIDENCE.items():
        if quote in (body or ""):
            return intent
    return "UNCLEAR"


def classification(body: str) -> ReplyClassification:
    intent = intent_for(body)
    return ReplyClassification(
        intent=intent, confidence=0.4 if intent == "UNCLEAR" else 0.95, summary=f"Load test reply: {intent}.",
        evidence_quote=EVIDENCE[intent],
        issue_description="Interface not responding." if intent == "BLOCKED" else None)


@dataclass(frozen=True)
class DelayModel:
    """Model latency in seconds. p95 <= mean (or 0) = constant; else a lognormal with that mean and p95."""

    mean: float = 0.0
    p95: float = 0.0

    def __post_init__(self) -> None:
        if self.mean < 0 or self.p95 < 0:
            raise ValueError("delays must be >= 0")

    def _params(self) -> tuple[float, float] | None:
        if self.mean <= 0 or self.p95 <= self.mean:
            return None
        ratio = min(self.p95 / self.mean, 3.8)  # a lognormal cannot have p95/mean above e^(1.645^2/2) ~ 3.87
        z = 1.6449
        sigma = z - math.sqrt(max(z * z - 2 * math.log(ratio), 0.0))
        return math.log(self.mean) - sigma * sigma / 2, sigma

    def sample(self, rng: random.Random) -> float:
        params = self._params()
        if params is None:
            return self.mean
        return rng.lognormvariate(*params)


@dataclass
class CallStats:
    """Shared counters (thread-safe): logical classify calls, SDK attempts, time inside the model."""

    calls: int = 0
    attempts: int = 0
    errors: int = 0
    model_seconds: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, **kw: float) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k) + v)

    def as_dict(self) -> dict:
        return {"calls": self.calls, "attempts": self.attempts, "errors": self.errors,
                "model_seconds": round(self.model_seconds, 3)}


class StubAnthropic:
    """Stands in for anthropic.Anthropic: only messages.parse() is used by AnthropicLLMClient."""

    def __init__(self, delay: DelayModel, *, error_rate: float, timeout_rate: float, timeout_s: float,
                 rng: random.Random, stats: CallStats, sleep: Callable[[float], None]) -> None:
        self.messages = self
        self._delay, self._err, self._tmo, self._timeout_s = delay, error_rate, timeout_rate, timeout_s
        self._rng, self._stats, self._sleep = rng, stats, sleep
        self._lock = threading.Lock()

    def parse(self, **kwargs) -> SimpleNamespace:  # noqa: ANN003
        self._stats.add(attempts=1)
        with self._lock:
            roll, delay = self._rng.random(), self._delay.sample(self._rng)
        if roll < self._tmo:
            self._sleep(self._timeout_s)
            raise anthropic.APITimeoutError(request=_REQ)
        if roll < self._tmo + self._err:
            self._sleep(min(delay, 1.0))
            raise anthropic.APIStatusError("HTTP 529 overloaded", response=_http.Response(529, request=_REQ), body=None)
        self._sleep(delay)
        content = kwargs["messages"][0]["content"]
        m = _BODY_RE.search(content)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=classification(m.group(1) if m else ""),
                               _request_id="req_loadtest", usage=SimpleNamespace(input_tokens=600, output_tokens=60))


class SimpleFakeLLM:
    def __init__(self, delay: DelayModel, *, rng: random.Random, stats: CallStats,
                 sleep: Callable[[float], None]) -> None:
        self._delay, self._rng, self._stats, self._sleep = delay, rng, stats, sleep

    def classify_reply(self, *, task_id, task_name, subject, body) -> ClassifierResult:  # noqa: ANN001
        self._stats.add(attempts=1)
        self._sleep(self._delay.sample(self._rng))
        return ClassifierResult(classification=classification(body), model="loadtest-simple",
                                input_tokens=600, output_tokens=60)


class CountingLLM:
    """The LLMClient the agent gets: counts logical calls and the wall time spent inside the model."""

    def __init__(self, inner, stats: CallStats) -> None:  # noqa: ANN001
        self._inner, self.stats = inner, stats

    def classify_reply(self, **kw) -> ClassifierResult:  # noqa: ANN003
        t0 = time.perf_counter()
        try:
            res = self._inner.classify_reply(**kw)
        finally:
            self.stats.add(calls=1, model_seconds=time.perf_counter() - t0)
        if res.error:
            self.stats.add(errors=1)
        return res


def make_llm(mode: str, settings: Settings, delay: DelayModel, *, error_rate: float = 0.0, timeout_rate: float = 0.0,
             seed: int = 0, sleep: Callable[[float], None] = time.sleep) -> CountingLLM:
    if not (0 <= error_rate <= 1 and 0 <= timeout_rate <= 1 and error_rate + timeout_rate <= 1):
        raise ValueError("error_rate and timeout_rate must be in 0..1 and add up to at most 1")
    stats, rng = CallStats(), random.Random(seed)
    if mode == "simple":
        return CountingLLM(SimpleFakeLLM(delay, rng=rng, stats=stats, sleep=sleep), stats)
    if mode == "sdk":
        stub = StubAnthropic(delay, error_rate=error_rate, timeout_rate=timeout_rate,
                             timeout_s=settings.llm_timeout_seconds, rng=rng, stats=stats, sleep=sleep)
        return CountingLLM(AnthropicLLMClient(settings, client=stub, sleep=sleep, model="loadtest-sdk-stub"), stats)
    raise ValueError("mode must be 'sdk' or 'simple'")
