"""Structured (JSON-lines) logging with the standard library only.

WHY: one JSON object per line is easy to grep in `docker compose logs` and to
ship to a log tool later. Pass fields via `extra={"fields": {...}}`; never put
secrets or email text in them.

Defence in depth (Phase 9): every finished line - message, fields AND traceback - is
passed through cutover.redact: configured secret values become ****, email addresses
keep only their first two characters. Tracebacks never contain SQL parameter values
because the engines use hide_parameters=True (db.py).
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable
from datetime import UTC, datetime

from cutover.redact import redact


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(payload, default=str), self._secrets)


def setup_logging(level: int = logging.INFO, secrets: Iterable[str] = ()) -> None:
    """secrets: values to mask wherever they appear (API key, mail password)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
