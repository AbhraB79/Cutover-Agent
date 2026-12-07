"""LLMClient interface and the Anthropic implementation (reply classification).

WHY an interface: handler tests use a fake client (no network, deterministic),
the agent uses Anthropic, and Azure OpenAI/Graph-era choices stay open.

Safety (golden rules 1, 3, 6):
- the model only fills engine.interpreter.ReplyClassification via structured
  outputs (the API guarantees the JSON schema; Sonnet/Opus 5.5 reject forced
  tool_choice, so structured outputs replace "forced tool use");
- any failure (network, 4xx/5xx after retries, refusal, truncation, schema)
  becomes ClassifierResult(error=...) and the handler puts the task On Hold;
- logs carry model, request id, token counts and latency only: never the email
  text and never the API key.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Protocol

import anthropic
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from cutover.config import Settings
from cutover.engine.interpreter import (
    SYSTEM_PROMPT,
    ClassifierResult,
    ReplyClassification,
    build_user_message,
)

log = logging.getLogger("cutover.llm")


class LLMClient(Protocol):
    def classify_reply(self, *, task_id: str | None, task_name: str | None, subject: str,
                       body: str) -> ClassifierResult:
        """Classify one reply. Must never raise: return ClassifierResult(error=...)."""
        ...


def is_retryable(exc: BaseException) -> bool:
    """Rate limits, overload/5xx and network problems are worth retrying; a 4xx
    (bad request, auth, not found) will fail the same way again."""
    if isinstance(exc, anthropic.APIConnectionError):  # includes APITimeoutError
        return True
    if isinstance(exc, anthropic.APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


class AnthropicLLMClient:
    def __init__(self, settings: Settings, *, client: anthropic.Anthropic | None = None,
                 sleep=time.sleep, model: str | None = None) -> None:  # noqa: ANN001 - sleep injectable for tests
        self._settings = settings
        self._model = model or settings.anthropic_model
        self._client = client
        self._sleep = sleep

    @property
    def model(self) -> str:
        return self._model

    def _get_client(self) -> anthropic.Anthropic:
        """Created lazily so a missing key only fails the call (-> On Hold), not startup.
        max_retries=0: tenacity owns retries, so the attempt count is exactly ours."""
        if self._client is None:
            key = self._settings.anthropic_api_key.get_secret_value()
            kwargs = {"api_key": key} if key else {}
            self._client = anthropic.Anthropic(timeout=self._settings.llm_timeout_seconds, max_retries=0, **kwargs)
        return self._client

    def classify_reply(self, *, task_id: str | None, task_name: str | None, subject: str,
                       body: str) -> ClassifierResult:
        started = time.monotonic()
        user = build_user_message(task_id=task_id, task_name=task_name, subject=subject, body=body)
        attempts = 0
        try:
            for attempt in Retrying(
                retry=retry_if_exception(is_retryable),
                stop=stop_after_attempt(self._settings.llm_max_retries + 1),
                wait=wait_exponential(multiplier=1, min=1, max=20),
                sleep=self._sleep,
                reraise=True,
            ):
                with attempt:
                    attempts += 1
                    response = self._get_client().messages.parse(
                        model=self._model,
                        max_tokens=self._settings.llm_max_tokens,
                        system=SYSTEM_PROMPT,
                        messages=[{"role": "user", "content": user}],
                        output_format=ReplyClassification,
                        output_config={"effort": "low"},  # simple classification: low effort is enough
                    )
        except Exception as exc:  # noqa: BLE001 - every failure must become "not understood"
            self._log(task_id, started, attempts, error=type(exc).__name__)
            return ClassifierResult(error=_describe(exc), model=self._model)

        usage = getattr(response, "usage", None)
        tokens = {"input_tokens": getattr(usage, "input_tokens", None),
                  "output_tokens": getattr(usage, "output_tokens", None)}
        error = None
        parsed = None
        if response.stop_reason == "refusal":
            error = "model refused to classify"
        elif response.stop_reason == "max_tokens":
            error = "model output truncated (max_tokens)"
        else:
            parsed = getattr(response, "parsed_output", None)
            if not isinstance(parsed, ReplyClassification):
                error, parsed = "model returned no structured output", None
        self._log(task_id, started, attempts, request_id=getattr(response, "_request_id", None),
                  stop_reason=response.stop_reason, error=error, **tokens)
        return ClassifierResult(classification=parsed, error=error, model=self._model, **tokens)

    def _log(self, task_id: str | None, started: float, attempts: int, **fields) -> None:  # noqa: ANN003
        level = logging.WARNING if fields.get("error") else logging.INFO
        log.log(level, "llm classify", extra={"fields": {
            "event": "llm_classify", "model": self._model, "task_id": task_id, "attempts": attempts,
            "latency_ms": round((time.monotonic() - started) * 1000), **fields}})


def _describe(exc: BaseException) -> str:
    """Short, secret-free error text for the interpretations row."""
    if isinstance(exc, anthropic.APIStatusError):
        return f"{type(exc).__name__} (HTTP {exc.status_code})"
    return type(exc).__name__


def make_llm_client(settings: Settings) -> LLMClient:
    return AnthropicLLMClient(settings)


# --- chat (FR-10/12/13): tool-using turns -------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass(frozen=True)
class ChatTurn:
    """One model response. `content` is appended to the history unchanged (it may hold
    thinking blocks the API needs back); error set => the caller shows a fallback."""

    content: list = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str = ""
    stop_reason: str | None = None
    error: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class ChatLLM(Protocol):
    def create(self, *, system: str, messages: list, tools: list[dict]) -> ChatTurn:
        """One request. Must never raise: return ChatTurn(error=...)."""
        ...


class AnthropicChatLLM:
    """Messages API with client tools. tool_choice stays 'auto' (Sonnet/Opus 5.5 reject
    forced tool use); every tool is strict, so arguments always match their schema."""

    def __init__(self, settings: Settings, *, client: anthropic.Anthropic | None = None,
                 sleep=time.sleep) -> None:  # noqa: ANN001
        self._inner = AnthropicLLMClient(settings, client=client, sleep=sleep)
        self._settings = settings

    def create(self, *, system: str, messages: list, tools: list[dict]) -> ChatTurn:
        started = time.monotonic()
        model = self._inner.model
        attempts = 0
        try:
            for attempt in Retrying(
                retry=retry_if_exception(is_retryable),
                stop=stop_after_attempt(self._settings.llm_max_retries + 1),
                wait=wait_exponential(multiplier=1, min=1, max=20),
                sleep=self._inner._sleep,
                reraise=True,
            ):
                with attempt:
                    attempts += 1
                    response = self._inner._get_client().messages.create(
                        model=model, max_tokens=self._settings.llm_max_tokens, system=system, messages=messages,
                        tools=tools, tool_choice={"type": "auto"}, output_config={"effort": "low"})
        except Exception as exc:  # noqa: BLE001
            _log_chat(model, started, attempts, error=type(exc).__name__)
            return ChatTurn(error=_describe(exc), model=model)

        usage = getattr(response, "usage", None)
        tokens = {"input_tokens": getattr(usage, "input_tokens", None),
                  "output_tokens": getattr(usage, "output_tokens", None)}
        calls = [ToolCall(b.id, b.name, dict(b.input or {})) for b in response.content if b.type == "tool_use"]
        text = "".join(b.text for b in response.content if b.type == "text")
        error = {"refusal": "model refused", "max_tokens": "response truncated (max_tokens)"}.get(
            response.stop_reason)
        _log_chat(model, started, attempts, request_id=getattr(response, "_request_id", None),
                  stop_reason=response.stop_reason, tool_calls=[c.name for c in calls], error=error, **tokens)
        return ChatTurn(content=list(response.content), tool_calls=calls, text=text, stop_reason=response.stop_reason,
                        error=error, model=model, **tokens)


def _log_chat(model: str, started: float, attempts: int, **fields) -> None:  # noqa: ANN003
    """Metadata only: never the question, the answer or tool data."""
    level = logging.WARNING if fields.get("error") else logging.INFO
    log.log(level, "llm chat", extra={"fields": {"event": "llm_chat", "model": model, "attempts": attempts,
                                                 "latency_ms": round((time.monotonic() - started) * 1000),
                                                 **fields}})


def make_chat_llm(settings: Settings) -> ChatLLM:
    return AnthropicChatLLM(settings)


# --- Phase 12: is this an overdue / schedule question? (structured output, two values) ------


class TopicClassifier(Protocol):
    def classify_topic(self, question: str):  # noqa: ANN201 - engine.leader_brief.TopicResult
        """Must never raise: return TopicResult(error=...) and the caller uses the normal chat."""
        ...


class AnthropicTopicClassifier:
    """The fast model (ANTHROPIC_MODEL_FAST) fills engine.leader_brief.QuestionTopic via structured
    outputs. It never sees task data: only the question, delimited as untrusted text. Logs carry
    metadata only (never the question)."""

    def __init__(self, settings: Settings, *, client: anthropic.Anthropic | None = None,
                 sleep=time.sleep) -> None:  # noqa: ANN001
        self._inner = AnthropicLLMClient(settings, client=client, sleep=sleep, model=settings.anthropic_model_fast)
        self._settings = settings

    def classify_topic(self, question: str):  # noqa: ANN201
        from cutover.engine.leader_brief import TOPIC_SYSTEM, QuestionTopic, TopicResult, topic_message

        started = time.monotonic()
        model = self._inner.model
        attempts = 0
        try:
            for attempt in Retrying(
                retry=retry_if_exception(is_retryable),
                stop=stop_after_attempt(self._settings.llm_max_retries + 1),
                wait=wait_exponential(multiplier=1, min=1, max=20),
                sleep=self._inner._sleep,
                reraise=True,
            ):
                with attempt:
                    attempts += 1
                    response = self._inner._get_client().messages.parse(
                        model=model, max_tokens=self._settings.llm_max_tokens, system=TOPIC_SYSTEM,
                        messages=[{"role": "user", "content": topic_message(question)}],
                        output_format=QuestionTopic, output_config={"effort": "low"})
        except Exception as exc:  # noqa: BLE001 - any failure: the normal chat answers instead
            _log_topic(model, started, attempts, error=type(exc).__name__)
            return TopicResult(error=_describe(exc))

        usage = getattr(response, "usage", None)
        tokens = {"input_tokens": getattr(usage, "input_tokens", None),
                  "output_tokens": getattr(usage, "output_tokens", None)}
        parsed = getattr(response, "parsed_output", None)
        error = {"refusal": "model refused", "max_tokens": "output truncated (max_tokens)"}.get(response.stop_reason)
        if error is None and not isinstance(parsed, QuestionTopic):
            error = "model returned no structured output"
        _log_topic(model, started, attempts, request_id=getattr(response, "_request_id", None),
                   stop_reason=response.stop_reason, error=error, topic=None if error else parsed.topic, **tokens)
        return TopicResult(topic=None if error else parsed.topic, error=error, **tokens)


def _log_topic(model: str, started: float, attempts: int, **fields) -> None:  # noqa: ANN003
    level = logging.WARNING if fields.get("error") else logging.INFO
    log.log(level, "llm topic", extra={"fields": {"event": "llm_topic", "model": model, "attempts": attempts,
                                                  "latency_ms": round((time.monotonic() - started) * 1000),
                                                  **fields}})


def make_topic_classifier(settings: Settings) -> TopicClassifier:
    return AnthropicTopicClassifier(settings)
