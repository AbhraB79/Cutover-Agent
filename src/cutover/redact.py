"""Redaction helpers (Phase 9, M2/M3): what may appear in logs, audit reasons and the UI.

WHY central: exception text from SQLAlchemy, SMTP or Graph can carry message bodies,
addresses or credentials. Logs and stored error reasons go through these helpers, so
golden rules 6 and 8 hold even for errors nobody anticipated.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-]{1,64})@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")
MASK = "****"


def mask_email(match: re.Match) -> str:
    local, domain = match.group(1), match.group(2)
    return f"{local[:2]}{MASK}@{domain}"


# v0.26: secrets that only exist at run time (the Graph client secret from the secret store, access tokens).
# The adapter registers each value the moment it holds it; every redact() call then masks it as well, so logs,
# stored reasons and UI errors can never show it. Process-local, never persisted, never listed.
_RUNTIME_SECRETS: set[str] = set()
_MAX_RUNTIME_SECRETS = 64  # tokens rotate; keep the newest few


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        if len(_RUNTIME_SECRETS) >= _MAX_RUNTIME_SECRETS:
            _RUNTIME_SECRETS.pop()
        _RUNTIME_SECRETS.add(value)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Hide secret values (exact) and the local part of every email address."""
    for secret in (*secrets, *_RUNTIME_SECRETS):
        if secret and len(secret) >= 4:
            text = text.replace(secret, MASK)
    return EMAIL_RE.sub(mask_email, text)


def safe_error(exc: BaseException, secrets: Iterable[str] = (), limit: int = 200) -> str:
    """Error class plus a short redacted message: safe to store in a reason and show in the UI."""
    msg = " ".join(str(exc).split())
    msg = redact(msg, secrets)
    if len(msg) > limit:
        msg = msg[: limit - 3] + "..."
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
