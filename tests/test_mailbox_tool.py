"""Phase 3b: tools/test_mailbox (one email to my own address, read back via IMAP_FOLDER)."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_imap_smtp import ImapSmtpMailProvider
from cutover.config import Settings
from cutover.db import Event, MailboxCursor, Notification, init_db, make_engine, set_paused
from cutover.tools import test_mailbox
from mail_fakes import FakeImapServer, FakeSmtp
from test_mail_imap_smtp import FOLDER, ME, PASSWORD, T1

PLUS = "me+cutover@gmail.com"


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'tool.sqlite'}"


def cfg(db_url, **kw) -> Settings:
    base = {"database_url": db_url, "mail_provider": "mock", "mail_user": ME, "mail_password": PASSWORD,
            "allowlist_emails": f"{ME},{T1}", "dry_run": False, "imap_folder": FOLDER}
    return Settings(**{**base, **kw})


def run(settings, *argv, filtered=True):
    smtp, imap = FakeSmtp(), FakeImapServer({FOLDER: [], "INBOX": []})
    smtp.on_send = lambda msg: imap.add(FOLDER if filtered else "INBOX", msg.as_bytes())

    def factory(s, engine, clock):
        return ImapSmtpMailProvider(s, engine, clock, smtp_ssl_cls=smtp.ssl_cls, smtp_cls=smtp.plain_cls,
                                    imap_cls=imap.factory)

    code = test_mailbox.main(["--timeout", "0", *argv], settings=settings, provider_factory=factory,
                             sleep=lambda _: None)
    return code, smtp, imap


def notes(db_url):
    engine = make_engine(db_url)
    with Session(engine) as s:
        rows = list(s.scalars(select(Notification).where(Notification.kind == "mailbox_test")))
    engine.dispose()
    return rows


def test_pass_sends_one_email_and_reads_it_back(db_url, capsys):
    code, smtp, imap = run(cfg(db_url))
    out = capsys.readouterr().out
    assert code == 0 and "PASS" in out and PASSWORD not in out
    [(msg, _, to)] = smtp.sent
    assert to == [ME] and "[CUT:MAILBOX-TEST]" in msg["Subject"] and msg["Auto-Submitted"] == "auto-generated"
    assert all(ro for _, ro in imap.selects) and imap.body_fetched == []
    [n] = notes(db_url)
    assert (n.state, n.recipient, n.provider) == ("sent", ME, "imap_smtp")


def test_read_back_does_not_move_the_agent_cursor(db_url):
    run(cfg(db_url))
    engine = make_engine(db_url)
    with Session(engine) as s:
        assert s.get(MailboxCursor, FOLDER) is None
    engine.dispose()


def test_plus_address(db_url, capsys):
    code, smtp, _ = run(cfg(db_url, allowlist_emails=f"{ME},{PLUS}"), "--to", PLUS)
    assert code == 0 and smtp.sent[0][2] == [PLUS]


@pytest.mark.parametrize("to", ["someone@gmail.com", "me@other.com", "me+x@other.com"])
def test_to_must_be_my_own_mailbox(db_url, capsys, to):
    code, smtp, _ = run(cfg(db_url, allowlist_emails=f"{ME},{to}"), "--to", to)
    assert code == 1 and "own mailbox" in capsys.readouterr().out and smtp.connections == []


def test_fail_when_not_in_the_folder(db_url, capsys):
    code, smtp, _ = run(cfg(db_url), filtered=False)
    out = capsys.readouterr().out
    assert code == 1 and "FAIL" in out and "filter" in out.lower() and len(smtp.sent) == 1


def test_fail_dry_run_sends_nothing(db_url, capsys):
    code, smtp, _ = run(cfg(db_url, dry_run=True))
    assert code == 1 and "DRY_RUN" in capsys.readouterr().out and smtp.connections == []
    assert [n.state for n in notes(db_url)] == ["dry_run"]


def test_fail_not_allowlisted(db_url, capsys):
    code, smtp, _ = run(cfg(db_url, allowlist_emails=T1))
    assert code == 1 and "ALLOWLIST_EMAILS" in capsys.readouterr().out and smtp.connections == []


def test_fail_when_paused(db_url, capsys):
    from datetime import datetime

    engine = make_engine(db_url)
    init_db(engine)
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="hold", sim_utc=datetime(2026, 12, 5))
    engine.dispose()
    code, smtp, _ = run(cfg(db_url))
    assert code == 1 and "paused" in capsys.readouterr().out and smtp.connections == []


def test_fail_smtp_error_is_reported_without_secrets(db_url, capsys):
    import smtplib

    smtp, imap = FakeSmtp(login_error=smtplib.SMTPAuthenticationError(535, b"bad credentials")), FakeImapServer()

    def factory(s, engine, clock):
        return ImapSmtpMailProvider(s, engine, clock, smtp_ssl_cls=smtp.ssl_cls, smtp_cls=smtp.plain_cls,
                                    imap_cls=imap.factory)

    code = test_mailbox.main(["--timeout", "0"], settings=cfg(db_url), provider_factory=factory,
                             sleep=lambda _: None)
    out = capsys.readouterr().out
    assert code == 1 and "send failed" in out and PASSWORD not in out
    [n] = notes(db_url)
    assert n.state == "failed"


def test_bad_configuration(db_url, capsys):
    code, _, _ = run(cfg(db_url, imap_folder="INBOX"))
    assert code == 1 and "IMAP_FOLDER" in capsys.readouterr().out


def test_self_test_email_cannot_be_resent(db_url):
    from cutover.engine.notifier import render_notification

    run(cfg(db_url), filtered=False)
    engine = make_engine(db_url)
    with Session(engine) as s:
        n = s.scalars(select(Notification)).one()
        with pytest.raises(ValueError, match="not resent"):
            render_notification(s, n, cfg(db_url))
        assert s.scalars(select(Event).where(Event.event_type == "notification_sent")).one()
    engine.dispose()
