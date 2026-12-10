"""Mailbox self-test: send ONE email to MAIL_USER and read it back from IMAP_FOLDER.

    docker compose exec agent python -m cutover.tools.test_mailbox [--timeout 120]

Prints PASS or FAIL (exit code 0 / 1) and why. Works whatever MAIL_PROVIDER is set to,
so the mailbox can be checked before the agent is switched to it.

WHY it goes through the normal send path (notifier.prepare_notification + deliver)
instead of calling SMTP directly: the self-test email obeys exactly the same
OutboundGuard rules as every agent email (allow-list, DRY_RUN, pause, clock offset,
hourly cap), is audited, and counts toward MAX_OUTBOUND_PER_HOUR. So MAIL_USER must be
in ALLOWLIST_EMAILS and DRY_RUN must be false for it to send.

Reading back uses the adapter's read-only lookup by Message-ID: it stores nothing and
does not move the agent's mailbox cursor. The agent itself ignores this email (it skips
mail from MAIL_USER).

The email reaches IMAP_FOLDER only if a mailbox rule puts it there. For Gmail: a filter
"Subject contains [CUT:" -> "Apply the label" IMAP_FOLDER (see docs/RUNBOOK.md).
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from collections.abc import Callable

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import OutboundEmail
from cutover.adapters.mail_imap_smtp import ImapSmtpMailProvider
from cutover.clock import Clock, SimulatedClock
from cutover.config import Settings, get_settings
from cutover.db import Notification, init_db, make_engine, to_naive_utc
from cutover.engine.allowlist import effective_allowlist, resolve_settings
from cutover.engine.notifier import KIND_MAILBOX_TEST, NoteKey, NotifyReport, deliver, prepare_notification
from cutover.redact import safe_error

ACTOR = "test_mailbox"
TEST_TAG = "[CUT:MAILBOX-TEST]"
FILTER_HINT = ("Is there a mailbox rule that puts it into IMAP_FOLDER? Gmail: Settings -> Filters -> "
               "'Subject: [CUT:' -> Apply the label '{folder}'. If Gmail does not filter mail you send to "
               "yourself, retry with --to you+cutover@gmail.com (that exact address in ALLOWLIST_EMAILS); "
               "see docs/RUNBOOK.md.")

ProviderFactory = Callable[[Settings, Engine, Clock], ImapSmtpMailProvider]


def _fail(msg: str) -> int:
    print(f"FAIL: {msg}")
    return 1


def main(argv: list[str] | None = None, *, settings: Settings | None = None,
         provider_factory: ProviderFactory = ImapSmtpMailProvider,
         sleep: Callable[[float], None] = time.sleep) -> int:
    ap = argparse.ArgumentParser(description="Send one test email to MAIL_USER and read it back via IMAP_FOLDER")
    ap.add_argument("--timeout", type=int, default=120, help="seconds to wait for the email in the folder")
    ap.add_argument("--interval", type=int, default=5, help="seconds between folder checks")
    ap.add_argument("--to", default=None, help="recipient (default MAIL_USER; must be your own mailbox, e.g. a "
                                               "plus address, and in ALLOWLIST_EMAILS)")
    args = ap.parse_args(argv)

    settings = settings or get_settings()
    me = settings.mail_user
    if not me:
        return _fail("MAIL_USER is not set")
    to = (args.to or me).strip().lower()
    if to != me and (to.rpartition("@")[2] != me.rpartition("@")[2]
                     or to.rpartition("@")[0].split("+")[0] != me.rpartition("@")[0]):
        return _fail("--to must be MAIL_USER or a plus address of it (the test only mails your own mailbox)")

    engine = make_engine(settings.database_url)
    try:
        init_db(engine)
        with Session(engine) as s:  # v0.23: the EFFECTIVE allow-list (Admin upload, else ALLOWLIST_EMAILS)
            settings = resolve_settings(s, settings)
            allowed = effective_allowlist(s, settings)
        if not allowed.contains(to):
            return _fail(f"{'MAIL_USER' if to == me else '--to'} is not in ALLOWLIST_EMAILS "
                         "(the test email goes only to allow-listed addresses)")
        clock = SimulatedClock(engine, settings.tz)
        try:
            provider = provider_factory(settings, engine, clock)
        except ValueError as exc:
            return _fail(f"configuration: {exc}")
        return _run(engine, provider, settings, clock, to, args.timeout, args.interval, sleep)
    finally:
        engine.dispose()


def _run(engine: Engine, provider: ImapSmtpMailProvider, settings: Settings, clock: Clock, to: str,
         timeout: int, interval: int, sleep: Callable[[float], None]) -> int:
    me = settings.mail_user
    token = uuid.uuid4().hex[:10]
    prefix = settings.email_subject_prefix.strip()
    email = OutboundEmail(
        to=to, subject=f"{prefix} {TEST_TAG} Mailbox self-test {token}".strip(),
        body=f"Mailbox self-test {token}.\nSent by tools/test_mailbox to check SMTP sending and IMAP reading.\n"
             "The cutover agent ignores this email; it can be deleted.")
    key = NoteKey(task_id=None, kind=KIND_MAILBOX_TEST, recipient=to, sequence=int(time.time()))
    report = NotifyReport()

    print(f"1/2 Sending one test email via {settings.smtp_host}:{settings.smtp_port} ...")
    with Session(engine) as s, s.begin():
        n_id = prepare_notification(s, provider, settings, clock, key, lambda: email,
                                    to_naive_utc(clock.now()), report)
    if n_id is None:
        if report.paused or report.auto_paused:
            return _fail("the agent is paused (global pause / circuit breaker); resume it in the UI first")
        if report.dry_run:
            return _fail("DRY_RUN is on: the email was recorded but not sent (set DRY_RUN=false to test)")
        reason = report.skipped[0][1] if report.skipped else "refused by OutboundGuard"
        return _fail(f"not sent: {reason}")
    try:
        mid = deliver(engine, provider, clock, n_id, email, actor=ACTOR, report=report, settings=settings)
    except Exception as exc:  # noqa: BLE001 - report any failure as FAIL, never a traceback with secrets
        return _fail(f"send failed: {safe_error(exc)}")
    if mid is None:
        with Session(engine) as s:
            why = s.scalar(select(Notification.reason).where(Notification.id == n_id))
        return _fail(f"send failed: {why or 'see the notification reason'}")
    print(f"    sent, Message-ID {mid}")

    print(f"2/2 Waiting up to {timeout}s for it in IMAP folder '{settings.imap_folder}' (read-only) ...")
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = provider.find_by_message_id(mid)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"IMAP read failed: {safe_error(exc)}")
        if found is not None:
            if found.from_addr != me or found.task_id != "MAILBOX-TEST":
                return _fail("a message with this Message-ID was found but its sender or tag is wrong")
            print(f"    found (SPF={found.spf or 'n/a'}, DKIM={found.dkim or 'n/a'}; "
                  "self-sent mail often carries no authentication results)")
            print("PASS: sent via SMTP and read back from IMAP_FOLDER")
            return 0
        if time.monotonic() >= deadline:
            return _fail(f"sent, but not found in '{settings.imap_folder}' within {timeout}s. "
                         + FILTER_HINT.format(folder=settings.imap_folder))
        sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
