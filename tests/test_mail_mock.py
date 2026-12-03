"""Mock mailbox: outbound storage, inbound injection, fetch-once, subject tags."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import OutboundEmail, clean_header, extract_task_tag, task_tag
from cutover.adapters.mail_mock import AGENT_ADDRESS, MockMailProvider
from cutover.db import Message, init_db, make_engine
from plan_helpers import FixedClock

CLOCK = FixedClock(datetime(2026, 12, 5, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")))


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    yield eng
    eng.dispose()


def test_tags():
    assert task_tag("TS-Basis-001") == "[CUT:TS-Basis-001]"
    assert extract_task_tag("Re: [PoC] [CUT:TS-NEO-F-004] Action required") == "TS-NEO-F-004"
    assert extract_task_tag("RE: RE: [CUT:A] [CUT:A]") == "A"  # same tag twice is fine
    assert extract_task_tag("[CUT:A] and [CUT:B]") is None  # two tasks: ambiguous
    assert extract_task_tag("no tag") is None and extract_task_tag(None) is None


def test_clean_header_blocks_injection():
    assert clean_header("Name\r\nBcc: evil@x.com") == "Name Bcc: evil@x.com"


def test_send_stores_outbound(engine):
    mp = MockMailProvider(engine, CLOCK)
    mid = mp.send(OutboundEmail(to="tester1@example.com", subject="[CUT:A] hi", body="body", task_id="A"))
    with Session(engine) as s:
        m = s.scalars(select(Message)).one()
    assert m.direction == "out" and m.message_id == mid and m.provider == "mock"
    assert m.from_addr == AGENT_ADDRESS and m.to_addr == "tester1@example.com"
    assert m.task_id == "A" and m.auto_submitted and not m.dry_run
    assert m.sim_utc == datetime(2026, 12, 5, 4, 30)
    assert not mp.is_real


def test_inject_and_fetch_once(engine):
    mp = MockMailProvider(engine, CLOCK)
    mp.inject_inbound(from_addr="Tester1@Example.com", subject="Re: [CUT:A] x", body="DONE")
    first = mp.fetch_new()
    assert len(first) == 1
    msg = first[0]
    assert msg.task_id == "A" and msg.from_addr == "tester1@example.com" and msg.body == "DONE"
    assert not msg.auto_submitted
    assert mp.fetch_new() == []
    mp.inject_inbound(from_addr="t@example.com", subject="[CUT:B] y", body="BLOCKED", auto_submitted=True)
    again = mp.fetch_new()
    assert [m.task_id for m in again] == ["B"] and again[0].auto_submitted
