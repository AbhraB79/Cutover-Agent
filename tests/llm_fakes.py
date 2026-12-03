"""Fake LLM client and reply fixtures for tests (import: from llm_fakes import ...)."""

from __future__ import annotations

import json
from pathlib import Path

from cutover.engine.interpreter import ClassifierResult, ReplyClassification

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replies.json"


def load_cases() -> list[dict]:
    return json.loads(FIXTURES.read_text(encoding="utf-8"))["cases"]


def result(intent: str = "COMPLETED", confidence: float = 0.95, evidence_quote: str = "done",
           summary: str = "summary", **kw) -> ClassifierResult:
    return ClassifierResult(
        classification=ReplyClassification(intent=intent, confidence=confidence, evidence_quote=evidence_quote,
                                           summary=summary, **kw),
        model="fake-model", input_tokens=100, output_tokens=20)


class FakeLLM:
    """Returns a fixed ClassifierResult (or one per body) and records every call."""

    def __init__(self, default: ClassifierResult | None = None, by_body: dict[str, ClassifierResult] | None = None):
        self.default = default or result()
        self.by_body = by_body or {}
        self.calls: list[dict] = []

    def classify_reply(self, *, task_id, task_name, subject, body) -> ClassifierResult:  # noqa: ANN001
        self.calls.append({"task_id": task_id, "task_name": task_name, "subject": subject, "body": body})
        return self.by_body.get(body, self.default)


class ErrorLLM(FakeLLM):
    """Simulates an API failure (after retries)."""

    def __init__(self, error: str = "APIConnectionError"):
        super().__init__(ClassifierResult(error=error, model="fake-model"))


# --- chat fakes ---------------------------------------------------------------------------

from cutover.adapters.llm import ChatTurn, ToolCall  # noqa: E402

_ids = iter(range(1, 10_000))


def tool_turn(*calls: tuple[str, dict]) -> ChatTurn:
    """A model turn that calls tools: tool_turn(("list_tasks", {...}), ...)."""
    tcs = [ToolCall(f"toolu_{next(_ids)}", name, args) for name, args in calls]
    return ChatTurn(content=[{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tcs],
                    tool_calls=tcs, stop_reason="tool_use", model="fake-chat", input_tokens=50, output_tokens=10)


def final_turn(answer: str, task_ids: list[str] | None = None) -> ChatTurn:
    return tool_turn(("final_answer", {"answer": answer, "task_ids": task_ids or []}))


class ScriptedChatLLM:
    """Plays back turns in order. A turn may be a callable(messages) -> ChatTurn, so a
    test can react to tool results (e.g. a 'fooled' model following injected text)."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.requests: list[dict] = []

    def create(self, *, system, messages, tools):  # noqa: ANN001
        import copy

        self.requests.append({"system": system, "messages": copy.deepcopy(messages), "tools": tools})
        if not self.turns:
            return ChatTurn(error="script exhausted", model="fake-chat")
        t = self.turns.pop(0)
        return t(messages) if callable(t) else t

    def tool_results(self) -> list[dict]:
        """Every tool_result block the model has been sent, parsed."""
        out = []
        for req in self.requests:
            for m in req["messages"]:
                if m["role"] == "user" and isinstance(m["content"], list):
                    out.extend(m["content"])
        seen, uniq = set(), []
        for b in out:
            if b["tool_use_id"] not in seen:
                seen.add(b["tool_use_id"])
                uniq.append(b)
        return uniq
