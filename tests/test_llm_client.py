"""AnthropicLLMClient: retries, failure -> error result, structured output, safe logs.
The SDK client is replaced by a stub: no network in tests."""

import logging
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from cutover.adapters.llm import AnthropicLLMClient, is_retryable
from cutover.config import Settings
from cutover.engine.interpreter import SYSTEM_PROMPT, ReplyClassification

REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
BODY = "DONE secret-body-text"
KEY = "sk-ant-test-key-must-not-leak"


def status_error(cls, code):
    return cls(message=f"HTTP {code}", response=httpx2.Response(code, request=REQ), body=None)


def ok_response(stop_reason="end_turn", parsed=True):
    c = ReplyClassification(intent="COMPLETED", confidence=0.9, summary="done", evidence_quote="DONE")
    return SimpleNamespace(stop_reason=stop_reason, parsed_output=c if parsed else None, _request_id="req_1",
                           usage=SimpleNamespace(input_tokens=321, output_tokens=45))


class StubClient:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.messages = self

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out


def client(*outcomes, **kw):
    stub = StubClient(*outcomes)
    s = Settings(database_url="sqlite://", anthropic_api_key=KEY, anthropic_model="claude-sonnet-5-5",
                 llm_max_retries=2, **kw)
    return AnthropicLLMClient(s, client=stub, sleep=lambda _s: None), stub


def classify(c):
    return c.classify_reply(task_id="TS-1", task_name="Open client", subject="Re: [CUT:TS-1]", body=BODY)


def test_success_uses_structured_output_and_settings():
    c, stub = client(ok_response())
    res = classify(c)
    assert res.error is None and res.classification.intent == "COMPLETED"
    assert (res.model, res.input_tokens, res.output_tokens) == ("claude-sonnet-5-5", 321, 45)
    call = stub.calls[0]
    assert call["model"] == "claude-sonnet-5-5" and call["output_format"] is ReplyClassification
    assert call["system"] == SYSTEM_PROMPT and "tool_choice" not in call and "temperature" not in call
    assert "<email>" in call["messages"][0]["content"] and BODY in call["messages"][0]["content"]


@pytest.mark.parametrize("err", [
    status_error(anthropic.RateLimitError, 429),
    status_error(anthropic.InternalServerError, 500),
    status_error(anthropic.APIStatusError, 529),
    anthropic.APIConnectionError(request=REQ),
    anthropic.APITimeoutError(request=REQ),
])
def test_retryable_errors_are_retried(err):
    c, stub = client(err, ok_response())
    assert classify(c).error is None and len(stub.calls) == 2


def test_gives_up_after_max_retries():
    errs = [status_error(anthropic.RateLimitError, 429) for _ in range(3)]
    c, stub = client(*errs)
    res = classify(c)
    assert res.classification is None and res.error == "RateLimitError (HTTP 429)" and len(stub.calls) == 3


@pytest.mark.parametrize("err", [status_error(anthropic.BadRequestError, 400),
                                 status_error(anthropic.AuthenticationError, 401)])
def test_client_errors_are_not_retried(err):
    c, stub = client(err)
    assert classify(c).error and len(stub.calls) == 1
    assert not is_retryable(err)


@pytest.mark.parametrize("resp,msg", [
    (ok_response(stop_reason="refusal"), "refused"),
    (ok_response(stop_reason="max_tokens"), "truncated"),
    (ok_response(parsed=False), "no structured output"),
])
def test_unusable_responses_become_errors(resp, msg):
    c, _ = client(resp)
    res = classify(c)
    assert res.classification is None and msg in res.error and res.input_tokens == 321


def test_unexpected_exception_becomes_error():
    c, _ = client(ValueError("schema mismatch"))
    assert classify(c).error == "ValueError"


def test_logs_have_usage_but_no_body_or_key(caplog):
    caplog.set_level(logging.INFO, logger="cutover.llm")
    c, _ = client(status_error(anthropic.RateLimitError, 429), ok_response())
    classify(c)
    [rec] = [r for r in caplog.records if r.name == "cutover.llm"]
    f = rec.fields
    assert (f["input_tokens"], f["output_tokens"], f["request_id"], f["attempts"]) == (321, 45, "req_1", 2)
    assert "latency_ms" in f and f["model"] == "claude-sonnet-5-5"
    text = repr(rec.__dict__)
    assert "secret-body-text" not in text and KEY not in text


# --- chat client ----------------------------------------------------------------------------


class ChatStub:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out


def chat_response(stop_reason="tool_use"):
    blocks = [SimpleNamespace(type="text", text="Let me check."),
              SimpleNamespace(type="tool_use", id="toolu_1", name="get_task", input={"task_id": "A"})]
    return SimpleNamespace(content=blocks, stop_reason=stop_reason, _request_id="req_9",
                           usage=SimpleNamespace(input_tokens=500, output_tokens=60))


def chat_client(*outcomes):
    from cutover.adapters.llm import AnthropicChatLLM

    stub = ChatStub(*outcomes)
    s = Settings(database_url="sqlite://", anthropic_api_key=KEY, anthropic_model="claude-sonnet-5-5",
                 llm_max_retries=1)
    return AnthropicChatLLM(s, client=stub, sleep=lambda _s: None), stub


def test_chat_request_shape_and_parsing():
    c, stub = chat_client(chat_response())
    tools = [{"name": "get_task", "strict": True, "input_schema": {"type": "object"}}]
    turn = c.create(system="SYS", messages=[{"role": "user", "content": "q"}], tools=tools)
    call = stub.calls[0]
    assert call["tool_choice"] == {"type": "auto"} and call["tools"] is tools and call["system"] == "SYS"
    assert call["model"] == "claude-sonnet-5-5" and "temperature" not in call
    assert [(t.name, t.input) for t in turn.tool_calls] == [("get_task", {"task_id": "A"})]
    assert turn.text == "Let me check." and len(turn.content) == 2 and turn.error is None
    assert (turn.input_tokens, turn.output_tokens) == (500, 60)


def test_chat_errors_and_refusal():
    c, stub = chat_client(status_error(anthropic.RateLimitError, 429), status_error(anthropic.RateLimitError, 429))
    assert c.create(system="s", messages=[], tools=[]).error == "RateLimitError (HTTP 429)" and len(stub.calls) == 2
    c, _ = chat_client(chat_response(stop_reason="refusal"))
    assert c.create(system="s", messages=[], tools=[]).error == "model refused"


def test_chat_logs_metadata_only(caplog):
    caplog.set_level(logging.INFO, logger="cutover.llm")
    c, _ = chat_client(chat_response())
    c.create(system="s", messages=[{"role": "user", "content": "zebra-question"}], tools=[])
    [rec] = [r for r in caplog.records if r.fields.get("event") == "llm_chat"]
    assert rec.fields["tool_calls"] == ["get_task"] and rec.fields["input_tokens"] == 500
    assert "zebra" not in repr(rec.__dict__) and KEY not in repr(rec.__dict__)
