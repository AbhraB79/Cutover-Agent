"""Simulated replies (mock mailbox only): CLI and library function."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import OutboundEmail
from cutover.adapters.mail_mock import MockMailProvider, simulate_reply
from cutover.config import get_settings
from cutover.db import Message, init_db, make_engine
from cutover.tools import simulate_reply as cli
from plan_helpers import FixedClock

CLOCK = FixedClock(datetime(2026, 12, 5, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")))


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    yield eng
    eng.dispose()


def test_reply_threads_onto_last_email(engine):
    mp = MockMailProvider(engine, CLOCK)
    mid = mp.send(OutboundEmail(to="tester1@example.com", subject="[PoC] [CUT:A] Action required: X",
                                body="b", task_id="A"))
    msg = simulate_reply(engine, CLOCK, "A", "Tester1@example.com", "DONE - all good")
    assert msg.direction == "in" and msg.subject == "Re: [PoC] [CUT:A] Action required: X"
    assert msg.in_reply_to == mid and msg.task_id == "A" and msg.from_addr == "tester1@example.com"
    assert msg.body == "DONE - all good" and not msg.fetched


def test_reply_without_prior_email_still_tagged(engine):
    msg = simulate_reply(engine, CLOCK, "B", "x@example.com", "BLOCKED: interface down")
    assert msg.subject == "Re: [CUT:B]" and msg.in_reply_to is None


@pytest.mark.parametrize(("task_id", "sender", "text"), [("A", "not-an-email", "DONE"), ("A", "a@example.com", "  "),
                                                         ("bad id!", "a@example.com", "DONE")])
def test_reply_validation(engine, task_id, sender, text):
    with pytest.raises(ValueError):
        simulate_reply(engine, CLOCK, task_id, sender, text)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_cli_inserts_inbound(cli_env, capsys):
    assert cli.main(["TS-PM-001", "tester1@example.com", "DONE"]) == 0
    assert "TS-PM-001" in capsys.readouterr().out
    eng = make_engine(get_settings().database_url)
    with Session(eng) as s:
        m = s.scalars(select(Message)).one()
    assert m.direction == "in" and m.task_id == "TS-PM-001"
    eng.dispose()


def test_cli_refuses_non_mock_provider(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("MAIL_PROVIDER", "smtp")
    get_settings.cache_clear()
    assert cli.main(["TS-PM-001", "tester1@example.com", "DONE"]) == 2
    assert "mock" in capsys.readouterr().err


def test_cli_bad_input_exit_code(cli_env, capsys):
    assert cli.main(["TS-PM-001", "nope", "DONE"]) == 2
