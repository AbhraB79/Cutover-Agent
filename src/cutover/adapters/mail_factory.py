"""Pick the MailProvider from MAIL_PROVIDER."""

from __future__ import annotations

from sqlalchemy import Engine

from cutover.adapters.mail_base import MailProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.clock import Clock
from cutover.config import Settings


def make_mail_provider(settings: Settings, engine: Engine, clock: Clock) -> MailProvider:
    if settings.mail_provider == "mock":
        return MockMailProvider(engine, clock)
    if settings.mail_provider == "imap_smtp":
        from cutover.adapters.mail_imap_smtp import ImapSmtpMailProvider  # local: only when selected

        return ImapSmtpMailProvider(settings, engine, clock)
    # Fail fast and loudly rather than silently not sending (or sending the wrong way).
    raise ValueError(f"MAIL_PROVIDER={settings.mail_provider!r} is not supported (use mock or imap_smtp)")
