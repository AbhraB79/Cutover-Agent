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
