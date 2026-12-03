"""MailProvider interface and the plain message types it exchanges.

WHY an interface: the notifier must not care whether mail goes to the mock
(messages table), SMTP/IMAP (PoC) or Microsoft Graph (later). All safety rules
live in engine/ code, applied the same way for every provider.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

# Task IDs in the sample look like TS-Basis-001 / TS-NEO-F-004.
_TAG_RE = re.compile(r"\[CUT:([A-Za-z0-9._\-]+)\]")


def task_tag(task_id: str) -> str:
    return f"[CUT:{task_id}]"


def extract_task_tag(subject: str | None) -> str | None:
    """The single task id tagged in a subject. None if there is no tag or more than
    one different tag (one task per email: ambiguity is not guessed, FR-08)."""
    ids = set(_TAG_RE.findall(subject or ""))
    return ids.pop() if len(ids) == 1 else None


def clean_header(value: str) -> str:
    """Remove CR/LF so plan text can never inject extra mail headers."""
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


@dataclass(frozen=True)
class OutboundEmail:
    to: str
    subject: str
    body: str
    task_id: str | None = None
    in_reply_to: str | None = None
    # RFC 3834: tells mail servers / out-of-office tools this is automatic mail
    headers: dict[str, str] = field(default_factory=lambda: {"Auto-Submitted": "auto-generated"})


@dataclass(frozen=True)
class InboundEmail:
    message_id: str
    from_addr: str
    to_addr: str | None
    subject: str
    body: str
    received: datetime  # naive UTC (real time)
    task_id: str | None = None  # from the [CUT:<ID>] tag
    in_reply_to: str | None = None
    auto_submitted: bool = False
    auto_kind: str | None = None  # 'auto_reply' (out-of-office) / 'auto_generated'; None = a person
    spf: str | None = None  # filled by real providers (golden rule 8)
    dkim: str | None = None


class MailProvider(ABC):
    name: str = "base"
    # True only for providers that deliver to real mailboxes. There is NO default
    # (Phase 9): every provider class must declare it, so a real adapter can never
    # skip DRY_RUN / clock-offset / hourly-cap checks by forgetting the flag.
    is_real: bool

    def __init_subclass__(cls, **kw) -> None:  # noqa: ANN003
        super().__init_subclass__(**kw)
        if not any("is_real" in vars(k) for k in cls.__mro__ if k is not MailProvider):
            raise TypeError(f"{cls.__name__} must declare is_real = True/False")

    @abstractmethod
    def send(self, email: OutboundEmail) -> str:
        """Deliver one email; return the provider's message id. Raise on failure."""

    @abstractmethod
    def fetch_new(self) -> list[InboundEmail]:
        """Inbound messages not returned before (each message is returned once)."""
