"""Mock mail provider: the `messages` table is the mailbox.

Nothing ever leaves the machine. The Simulated Inbox page and the
simulate_reply CLI write inbound messages here; the agent reads them with
fetch_new() exactly as it will later read IMAP.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import (
    InboundEmail,
    MailProvider,
    OutboundEmail,
    clean_header,
    extract_task_tag,
    task_tag,
)
from cutover.clock import Clock
from cutover.db import Message, current_cycle_id, to_naive_utc, utcnow_naive

AGENT_ADDRESS = "cutover-agent@mock.local"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


def new_message_id(provider: str) -> str:
    return f"<{uuid.uuid4().hex}@{provider}.cutover>"


class MockMailProvider(MailProvider):
    name = "mock"
    is_real = False

    def __init__(self, engine: Engine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    def send(self, email: OutboundEmail) -> str:
        """'Deliver' by storing the message (committed: that is the delivery)."""
        mid = new_message_id(self.name)
        with Session(self._engine) as s, s.begin():
            s.add(Message(
                direction="out", provider=self.name, message_id=mid, in_reply_to=email.in_reply_to,
                from_addr=AGENT_ADDRESS, to_addr=email.to.lower(), subject=clean_header(email.subject),
                body=email.body, task_id=email.task_id,
                auto_submitted=email.headers.get("Auto-Submitted", "no").lower() != "no",
                real_utc=utcnow_naive(), sim_utc=to_naive_utc(self._clock.now()),
            ))
        return mid

    def fetch_new(self) -> list[InboundEmail]:
        with Session(self._engine) as s, s.begin():
            rows = list(s.scalars(select(Message)
                                  .where(Message.direction == "in", Message.fetched.is_(False),
                                         Message.cycle_id == current_cycle_id(s))
                                  .order_by(Message.id)))
            out = [InboundEmail(
                message_id=m.message_id, from_addr=m.from_addr, to_addr=m.to_addr, subject=m.subject,
                body=m.body, received=m.real_utc, task_id=m.task_id, in_reply_to=m.in_reply_to,
                auto_submitted=m.auto_submitted, auto_kind=m.auto_kind, spf=m.spf, dkim=m.dkim,
            ) for m in rows]
            for m in rows:
                m.fetched = True
        return out

    def inject_inbound(self, *, from_addr: str, subject: str, body: str, in_reply_to: str | None = None,
                       auto_submitted: bool = False, auto_kind: str | None = None) -> Message:
        """Put a message in the agent's inbox as if someone had replied (test/demo only)."""
        with Session(self._engine, expire_on_commit=False) as s, s.begin():
            msg = Message(
                direction="in", provider=self.name, message_id=new_message_id(self.name),
                in_reply_to=in_reply_to, from_addr=from_addr.strip().lower(), to_addr=AGENT_ADDRESS,
                subject=clean_header(subject), body=body, task_id=extract_task_tag(subject),
                auto_submitted=auto_submitted or auto_kind is not None,
                auto_kind=auto_kind if auto_kind else ("auto_generated" if auto_submitted else None),
                spf="pass", dkim="pass",  # mock mail is "authentic"
                real_utc=utcnow_naive(), sim_utc=to_naive_utc(self._clock.now()),
            )
            s.add(msg)
        return msg


def simulate_reply(engine: Engine, clock: Clock, task_id: str, from_email: str, text: str) -> Message:
    """A reply from from_email about task_id, threaded onto the last email for that task.

    Deliberately does NOT check that the sender is the assignee: FR-04/FR-08 must
    be testable with wrong senders too.
    """
    from_email = from_email.strip()
    if not _EMAIL_RE.match(from_email):
        raise ValueError(f"not an email address: {from_email!r}")
    if not text or not text.strip():
        raise ValueError("reply text is empty")
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"invalid task id: {task_id!r}")
    tag = task_tag(task_id)
    with Session(engine) as s:
        # Reply to the last email THIS person got about the task that carries the tag, as a
        # real person would. (Escalations to managers / Leadership deliberately carry no tag.)
        last = s.scalars(select(Message)
                         .where(Message.cycle_id == current_cycle_id(s),
                                Message.direction == "out", Message.task_id == task_id,
                                Message.to_addr == from_email.lower(), Message.dry_run.is_(False),
                                Message.subject.contains(tag))
                         .order_by(Message.id.desc()).limit(1)).first()
    subject = f"Re: {last.subject}" if last else f"Re: {tag}"
    return MockMailProvider(engine, clock).inject_inbound(
        from_addr=from_email, subject=subject, body=text, in_reply_to=last.message_id if last else None)
