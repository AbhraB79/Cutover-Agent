"""ChatProvider interface (FR-14 Teams-style group chats) and the types it exchanges.

WHY an interface: the engine decides who is in a chat and what it says; the provider
only delivers. The PoC uses MockChatProvider (rows in the DB, shown on the Simulated
Teams page). A Microsoft Graph adapter can replace it later without engine changes:

    create_chat    -> POST /chats  {chatType: "group", topic, members: users('<email>')}
    post_message   -> POST /chats/{chat-id}/messages  {body: {contentType: "text", content}}
    fetch_replies  -> GET /chats/{chat-id}/messages/delta (per chat the agent opened), keeping a
                      delta cursor; from.user (Entra-authenticated) -> sender + sender_verified

Graph has no idempotent "create chat", so the engine reserves a chat_posts row BEFORE
calling create_chat (at-most-once, golden rule 5); external_key is passed along so a
provider can de-duplicate too. Real providers (is_real=True) must pass
engine.outbound_guard.OutboundGuard.check_reserve() for every member first, exactly like real mail.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from cutover.adapters.mail_base import clean_header


@dataclass(frozen=True)
class ChatMember:
    email: str
    display_name: str | None = None


@dataclass(frozen=True)
class OutboundChat:
    topic: str
    members: tuple[ChatMember, ...]
    body: str  # the first message, plain text
    external_key: str  # e.g. "overdue_chat:<task>:<episode>"
    task_id: str | None = None

    def __post_init__(self) -> None:
        # plan text in the topic must never break out of its single line
        object.__setattr__(self, "topic", clean_header(self.topic)[:250])


@dataclass(frozen=True)
class InboundChatReply:
    """One message a PERSON posted in a chat the agent opened (inbound side, Teams replies).

    chat_id is the provider's thread id: the engine maps it to the task through its OWN
    chat_posts row, never through the text. sender_verified: the provider attests who posted
    it (Graph: an Entra-authenticated user; the mock: its own rows). body is untrusted text.
    """

    message_id: str
    chat_id: str
    sender: str
    body: str
    received: datetime  # naive UTC
    sender_verified: bool


class ChatProvider(ABC):
    name: str = "base"
    is_real: bool  # no default on purpose: see MailProvider.is_real

    def __init_subclass__(cls, **kw) -> None:  # noqa: ANN003
        super().__init_subclass__(**kw)
        if not any("is_real" in vars(k) for k in cls.__mro__ if k is not ChatProvider):
            raise TypeError(f"{cls.__name__} must declare is_real = True/False")

    @abstractmethod
    def create_chat(self, chat: OutboundChat) -> str:
        """Create a group chat with the members and topic; return the provider's chat id. Raise on failure."""

    @abstractmethod
    def post_message(self, chat_id: str, body: str) -> str:
        """Post one plain-text message to an existing chat; return its message id. Raise on failure."""

    @abstractmethod
    def fetch_replies(self) -> list[InboundChatReply]:
        """Replies posted by people (never the agent's own posts) since the last call, each returned
        once. Read-only towards the chat service. The engine decides everything else."""
