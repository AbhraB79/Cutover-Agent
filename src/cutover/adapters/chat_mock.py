"""Mock ChatProvider: the mock_chats / mock_chat_messages tables are 'Teams'.

Nothing leaves the machine. The Simulated Teams page reads these tables. A message with a
sender_email was posted by a person (simulate_chat_reply); fetch_replies hands each one to
the agent once (fetched), only from the test in progress.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider, InboundChatReply, OutboundChat
from cutover.clock import Clock
from cutover.db import MockChat, MockChatMessage, current_cycle_id, to_naive_utc, utcnow_naive


class MockChatProvider(ChatProvider):
    name = "mock"
    is_real = False

    def __init__(self, engine: Engine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    def create_chat(self, chat: OutboundChat) -> str:
        """Store the chat; the same external_key returns the existing chat (provider-side de-duplication)."""
        with Session(self._engine) as s, s.begin():
            existing = s.scalars(select(MockChat).where(MockChat.external_key == chat.external_key)).first()
            if existing is not None:
                return existing.chat_id
            chat_id = f"mockchat-{uuid.uuid4().hex}"
            s.add(MockChat(chat_id=chat_id, topic=chat.topic, task_id=chat.task_id, external_key=chat.external_key,
                           members_json=json.dumps([m.email.lower() for m in chat.members]),
                           real_utc=utcnow_naive(), sim_utc=to_naive_utc(self._clock.now())))
        return chat_id

    def post_message(self, chat_id: str, body: str) -> str:
        mid = f"mockmsg-{uuid.uuid4().hex}"
        with Session(self._engine) as s, s.begin():
            if s.get(MockChat, chat_id) is None:
                raise KeyError(f"no such chat {chat_id}")
            s.add(MockChatMessage(message_id=mid, chat_id=chat_id, body=body, real_utc=utcnow_naive(),
                                  sim_utc=to_naive_utc(self._clock.now())))
        return mid

    def fetch_replies(self) -> list[InboundChatReply]:
        """People's posts of the test in progress not yet handed over (each once). The mock attests
        its own rows, so sender_verified is True (a real provider reports what it authenticated)."""
        with Session(self._engine) as s, s.begin():
            rows = list(s.scalars(select(MockChatMessage)
                                  .where(MockChatMessage.sender_email.is_not(None), MockChatMessage.fetched.is_(False),
                                         MockChatMessage.cycle_id == current_cycle_id(s))
                                  .order_by(MockChatMessage.sim_utc, MockChatMessage.message_id)))
            out = [InboundChatReply(message_id=m.message_id, chat_id=m.chat_id, sender=m.sender_email, body=m.body,
                                    received=m.sim_utc, sender_verified=True) for m in rows]
            for m in rows:
                m.fetched = True
        return out


def simulate_chat_reply(engine: Engine, clock: Clock, chat_id: str, sender: str, text: str) -> str:
    """A person posts `text` in a mock chat (Simulated Teams / tests). Returns the message id.

    Deliberately does NOT check that the sender is a member or the assignee: the engine must
    refuse unauthorised senders itself. Refuses only what a chat service would: an unknown chat,
    an empty text, or a chat of a finished test (it is read-only).
    """
    sender = (sender or "").strip().lower()
    if "@" not in sender:
        raise ValueError(f"not an email address: {sender!r}")
    if not text or not text.strip():
        raise ValueError("reply text is empty")
    mid = f"mockmsg-{uuid.uuid4().hex}"
    with Session(engine) as s, s.begin():
        chat = s.get(MockChat, chat_id)
        if chat is None:
            raise KeyError(f"no such chat {chat_id}")
        if chat.cycle_id is not None and chat.cycle_id != current_cycle_id(s):
            raise ValueError("this chat belongs to an old test; old tests are read-only")
        s.add(MockChatMessage(message_id=mid, chat_id=chat_id, body=text.strip(), sender_email=sender,
                              real_utc=utcnow_naive(), sim_utc=to_naive_utc(clock.now())))
    return mid
