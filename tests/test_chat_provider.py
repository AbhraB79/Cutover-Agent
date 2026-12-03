"""ChatProvider contract (mock) and factory."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatMember, OutboundChat
from cutover.adapters.chat_factory import make_chat_provider
from cutover.adapters.chat_mock import MockChatProvider
from cutover.config import Settings
from cutover.db import MockChat, MockChatMessage, init_db, make_engine
from plan_helpers import FixedClock
from test_followup_runner import at


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path / 'c.db'}")
    init_db(e)
    yield e
    e.dispose()


def chat(key="overdue_chat:A:0", topic="[CUT:A] Overdue: Open client"):
    return OutboundChat(topic=topic, members=(ChatMember("Asha@Example.com", "Asha"), ChatMember("b@example.com")),
                        body="hello", external_key=key, task_id="A")


def test_mock_creates_chat_and_posts(engine):
    p = MockChatProvider(engine, FixedClock(at(10)))
    cid = p.create_chat(chat())
    mid = p.post_message(cid, "first message")
    with Session(engine) as s:
        c = s.get(MockChat, cid)
        [m] = s.scalars(select(MockChatMessage)).all()
    assert json.loads(c.members_json) == ["asha@example.com", "b@example.com"] and c.task_id == "A"
    assert (m.message_id, m.chat_id, m.body) == (mid, cid, "first message")
    assert str(c.sim_utc).startswith("2026-12-05 04:30")  # 10:00 IST as naive UTC


def test_mock_same_external_key_returns_same_chat(engine):
    p = MockChatProvider(engine, FixedClock(at(10)))
    assert p.create_chat(chat()) == p.create_chat(chat())
    assert p.create_chat(chat(key="overdue_chat:A:1")) != p.create_chat(chat())


def test_topic_is_single_line_and_post_to_unknown_chat_fails(engine):
    c = chat(topic="Bad\r\nBcc: x@evil.example")
    assert "\n" not in c.topic and "\r" not in c.topic
    with pytest.raises(KeyError):
        MockChatProvider(engine, FixedClock(at(10))).post_message("nope", "x")


def test_factory(engine):
    assert isinstance(make_chat_provider(Settings(database_url="sqlite://"), engine, FixedClock(at(10))),
                      MockChatProvider)
    with pytest.raises(ValueError, match="not available"):
        make_chat_provider(Settings(database_url="sqlite://", chat_provider="graph"), engine, FixedClock(at(10)))
