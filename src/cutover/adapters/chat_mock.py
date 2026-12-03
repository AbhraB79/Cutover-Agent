"""Mock ChatProvider: the mock_chats / mock_chat_messages tables are 'Teams'.

Nothing leaves the machine. The Simulated Teams page reads these tables.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider, OutboundChat
from cutover.clock import Clock
from cutover.db import MockChat, MockChatMessage, to_naive_utc, utcnow_naive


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
