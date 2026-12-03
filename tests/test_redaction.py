"""Phase 9: secrets and email text never reach logs, stored error reasons or the UI."""

import io
import json
import logging

import pytest
from sqlalchemy import text

from cutover.config import Settings
from cutover.db import make_engine
from cutover.logging_setup import JsonFormatter
from cutover.redact import redact, safe_error

KEY = "sk-ant-api03-SECRETSECRET"


def log_line(record_fn, secrets=(KEY,)):
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter(secrets))
    lg = logging.getLogger("test.redaction")
    lg.handlers[:] = [h]
    lg.propagate = False
    record_fn(lg)
    return buf.getvalue()


def test_redact_masks_secrets_and_email_local_parts():
    out = redact(f"auth {KEY} failed for asha.rao@example.com", [KEY])
    assert KEY not in out and "asha.rao" not in out and "as****@example.com" in out


def test_safe_error_is_short_and_redacted():
    e = ConnectionError(f"535 login failed for bob@corp.example with password {KEY} " + "x" * 500)
    s = safe_error(e, [KEY])
    assert s.startswith("ConnectionError: ") and KEY not in s and "bob@" not in s and len(s) < 230


def test_log_lines_mask_message_fields_and_tracebacks():
    def emit(lg):
        try:
            raise RuntimeError(f"body from carol@example.com with {KEY}")
        except RuntimeError:
            lg.error("send to carol@example.com", exc_info=True, extra={"fields": {"to": "carol@example.com"}})

    line = log_line(emit)
    assert "carol@" not in line and KEY not in line and "ca****@example.com" in line
    json.loads(line)  # still one valid JSON object


def test_db_errors_do_not_carry_parameter_values(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'x.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT NOT NULL UNIQUE)"))
        c.execute(text("INSERT INTO t (body) VALUES (:b)"), {"b": "CONFIDENTIAL reply text"})
    with pytest.raises(Exception) as info, engine.begin() as c:
        c.execute(text("INSERT INTO t (body) VALUES (:b)"), {"b": "CONFIDENTIAL reply text"})
    assert "CONFIDENTIAL" not in str(info.value)
    engine.dispose()


def test_status_page_config_masks_secrets_and_allowlist():
    s = Settings(database_url="postgresql://u:pw123@h/db", anthropic_api_key=KEY, mail_password="hunter22",
                 allowlist_emails="asha@example.com,ben@example.com", cutover_manager_email="cm@example.com")
    shown = " ".join(s.masked_dict().values())
    for secret in (KEY, "hunter22", "pw123", "asha@", "ben@", "cm@"):
        assert secret not in shown
    assert "2 address(es)" in shown

