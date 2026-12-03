"""Pick the ChatProvider from CHAT_PROVIDER (only 'mock' exists in the PoC)."""

from __future__ import annotations

from sqlalchemy import Engine

from cutover.adapters.chat_base import ChatProvider
from cutover.adapters.chat_mock import MockChatProvider
from cutover.clock import Clock
from cutover.config import Settings


def make_chat_provider(settings: Settings, engine: Engine, clock: Clock) -> ChatProvider:
    if settings.chat_provider == "mock":
        return MockChatProvider(engine, clock)
    # Fail fast: a typo must never silently drop (or misroute) the FR-14 chats.
    raise ValueError(f"CHAT_PROVIDER={settings.chat_provider!r} is not available yet (Microsoft Graph comes later)")
