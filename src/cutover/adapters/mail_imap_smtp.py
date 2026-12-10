"""Real mailbox for the PoC: send with SMTP, read one IMAP folder (MAIL_PROVIDER=imap_smtp).

The PoC uses the owner's own mailbox (golden rule 8), so this adapter is deliberately
narrow:

SENDING. smtplib over implicit TLS (port 465) or STARTTLS (any other port; refused if
the server does not offer it). From 'MAIL_FROM_NAME <MAIL_USER>', Reply-To MAIL_USER,
Auto-Submitted: auto-generated (RFC 3834: auto-responders must not answer us),
X-Cutover-Task, a unique Message-ID, the subject prefix, and a banner at the top of the
body saying this is a PoC. Whether a mail may leave at all is decided BEFORE send() is
called, by engine.outbound_guard.OutboundGuard; send() re-checks the allow-list only as a
last line of defence.

RECEIVING. Only IMAP_FOLDER, opened READ-ONLY (EXAMINE) and read with BODY.PEEK, so the
agent never marks, moves, flags or deletes mail; a wrapper refuses every other IMAP
command. Three filters, cheapest first:
  1. the server search returns only UIDs from allow-listed senders, newer than our cursor;
  2. for those, only a few header fields are fetched and checked exactly (sender
     allow-listed and not MAIL_USER, subject carries one [CUT:<ID>] tag);
  3. only then is the body fetched; automatic mail's body is never fetched at all.
Mail that fails a filter is not stored, not logged (only counted) and never reaches the
LLM. Accepted mail is stored in `messages` with the cleaned, capped body in the same
transaction that moves the folder cursor (mailbox_cursor), so a restart neither repeats
nor skips a message.

Credentials come only from Settings (env vars); the password is a SecretStr and is never
put in a log line or an exception message.
"""

from __future__ import annotations

import imaplib
import logging
import re
import smtplib
import ssl
from collections.abc import Iterator
from email import message_from_bytes
from email.message import EmailMessage, Message as MimeMessage
from email.policy import default as default_policy
from email.utils import formataddr, formatdate, make_msgid, parseaddr

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import InboundEmail, MailProvider, OutboundEmail, clean_header, extract_task_tag
from cutover.adapters.mail_parse import classify_auto, clean_body, extract_text, parse_auth_results
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import MailboxCursor, Message, record_event, to_naive_utc, utcnow_naive
from cutover.engine.allowlist import EffectiveAllowList, effective_allowlist

log = logging.getLogger("cutover.mail.imap_smtp")

NET_TIMEOUT_S = 30
FETCH_BATCH = 50
MAX_BODY_BYTES = 2_000_000  # larger mail is not read automatically (attachments); the Cutover Manager decides
HEADER_FIELDS = ("FROM", "SUBJECT", "MESSAGE-ID", "IN-REPLY-TO", "AUTO-SUBMITTED", "X-AUTOREPLY", "X-AUTORESPOND",
                 "PRECEDENCE", "AUTHENTICATION-RESULTS")
_HEADER_ITEM = f"(RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})])"
# Headers the adapter owns; callers cannot override them through OutboundEmail.headers.
_PROTECTED = {"from", "to", "cc", "bcc", "reply-to", "subject", "date", "message-id", "auto-submitted",
              "x-cutover-task", "in-reply-to", "references", "content-type", "content-transfer-encoding",
              "mime-version"}
# Folders that would expose the whole mailbox, never IMAP_FOLDER (golden rule 8).
_FORBIDDEN_FOLDER = re.compile(r"^(inbox|\[gmail\]|\[google mail\])", re.I)
_SAFE_SEARCH_VALUE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~@<>\-]+$")
# FETCH items that set \Seen: BODY[...] (not BODY.PEEK[...]), RFC822, RFC822.TEXT
_MARKS_SEEN = re.compile(r"(?<!\.)\bBODY\[|\bRFC822(?!\.SIZE|\.HEADER)\b")
_UID_RE = re.compile(rb"\bUID (\d+)")
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE (\d+)")


class ReadOnlyViolation(RuntimeError):
    """Raised when code tries an IMAP command that could change the mailbox."""


def banner(settings: Settings) -> str:
    owner = settings.mail_owner_name.strip() or settings.mail_user
    return (f"Automated message from a proof-of-concept cutover agent run by {owner}. "
            "If unexpected, please ignore.")


def _quote(value: str) -> str:
    """IMAP quoted string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _from_any(senders: list[str]) -> str:
    """'OR OR FROM "a" FROM "b" FROM "c"' (IMAP OR takes exactly two keys)."""
    keys = [f"FROM {_quote(s)}" for s in senders]
    return "OR " * (len(keys) - 1) + " ".join(keys)


def _chunks(items: list[int], size: int) -> Iterator[list[int]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class _ReadOnlyImap:
    """The only IMAP surface the adapter uses: EXAMINE, UID SEARCH, UID FETCH (PEEK)."""

    _ALLOWED_UID = {"SEARCH", "FETCH"}

    def __init__(self, conn: imaplib.IMAP4) -> None:
        self._c = conn

    def login(self, user: str, password: str) -> None:
        self._c.login(user, password)

    def examine(self, folder: str) -> tuple[int, int | None]:
        """Open read-only; returns (UIDVALIDITY, UIDNEXT or None)."""
        typ, _ = self._c.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError("IMAP folder could not be opened (check IMAP_FOLDER)")
        validity = self._number("UIDVALIDITY")
        if validity is None:
            raise RuntimeError("IMAP server sent no UIDVALIDITY")
        return validity, self._number("UIDNEXT")

    def _number(self, code: str) -> int | None:
        _, data = self._c.response(code)
        value = data[0] if data else None
        return int(value) if value not in (None, b"", "") else None

    def uid(self, command: str, *args: str) -> list:
        if command.upper() not in self._ALLOWED_UID:
            raise ReadOnlyViolation(f"IMAP UID {command} is not allowed: the folder is read-only")
        if command.upper() == "FETCH" and any(_MARKS_SEEN.search(a.upper()) for a in args[1:]):
            raise ReadOnlyViolation("IMAP FETCH without PEEK would mark mail as read")
        typ, data = self._c.uid(command, *args)
        if typ != "OK":
            raise RuntimeError(f"IMAP UID {command} failed")
        return data

    def logout(self) -> None:
        try:
            self._c.logout()
        except Exception:  # noqa: BLE001 - best effort; nothing to undo on a read-only session
            pass


def _parse_fetch(data: list) -> dict[int, tuple[int | None, bytes]]:
    """imaplib FETCH response -> {uid: (rfc822 size, literal bytes)}."""
    out: dict[int, tuple[int | None, bytes]] = {}
    for item in data:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta, payload = item[0], item[1]
        uid = _UID_RE.search(meta)
        if uid is None:
            continue
        size = _SIZE_RE.search(meta)
        out[int(uid.group(1))] = (int(size.group(1)) if size else None, payload or b"")
    return out


class ImapSmtpMailProvider(MailProvider):
    name = "imap_smtp"
    is_real = True

    def __init__(self, settings: Settings, engine: Engine, clock: Clock, *,
                 smtp_ssl_cls=smtplib.SMTP_SSL, smtp_cls=smtplib.SMTP,  # noqa: ANN001 - injectable for tests
                 imap_cls=imaplib.IMAP4_SSL) -> None:  # noqa: ANN001
        if not settings.mail_user or "@" not in settings.mail_user:
            raise ValueError("MAIL_PROVIDER=imap_smtp needs MAIL_USER (the mailbox address)")
        if not settings.mail_password.get_secret_value():
            raise ValueError("MAIL_PROVIDER=imap_smtp needs MAIL_PASSWORD (an app password)")
        folder = settings.imap_folder.strip()
        if not folder or _FORBIDDEN_FOLDER.match(folder):
            raise ValueError("IMAP_FOLDER must be a dedicated label/folder, not INBOX or a [Gmail] system folder")
        self._s = settings
        self._engine = engine
        self._clock = clock
        self._folder = folder
        self._smtp_ssl_cls, self._smtp_cls, self._imap_cls = smtp_ssl_cls, smtp_cls, imap_cls

    # --- sending ------------------------------------------------------------------------

    def build_message(self, email: OutboundEmail) -> EmailMessage:
        """The exact MIME message send() delivers (separate so tests can inspect it)."""
        user = self._s.mail_user
        msg = EmailMessage()
        msg["From"] = formataddr((clean_header(self._s.mail_from_name), user))
        msg["To"] = clean_header(email.to)
        msg["Reply-To"] = user
        msg["Subject"] = self._subject(email.subject)
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(idstring="cutover", domain=user.rpartition("@")[2])
        msg["Auto-Submitted"] = "auto-generated"
        if email.task_id:
            msg["X-Cutover-Task"] = clean_header(email.task_id)
        if email.in_reply_to:
            msg["In-Reply-To"] = clean_header(email.in_reply_to)
            msg["References"] = clean_header(email.in_reply_to)
        for key, value in email.headers.items():
            if key.lower() not in _PROTECTED:
                msg[clean_header(key)] = clean_header(value)
        msg.set_content(f"{banner(self._s)}\n\n{email.body}")
        return msg

    def _subject(self, subject: str) -> str:
        prefix = self._s.email_subject_prefix.strip()
        text = clean_header(subject)
        return text if not prefix or text.startswith(prefix) else f"{prefix} {text}"

    def _smtp(self) -> smtplib.SMTP:
        ctx = ssl.create_default_context()
        if self._s.smtp_port == 465:
            return self._smtp_ssl_cls(self._s.smtp_host, self._s.smtp_port, timeout=NET_TIMEOUT_S, context=ctx)
        conn = self._smtp_cls(self._s.smtp_host, self._s.smtp_port, timeout=NET_TIMEOUT_S)
        try:
            conn.ehlo()
            conn.starttls(context=ctx)  # raises if the server does not offer STARTTLS: never send in clear
            conn.ehlo()
        except Exception:
            conn.close()
            raise
        return conn

    def send(self, email: OutboundEmail) -> str:
        to = email.to.strip().lower()
        if not self._allowed().contains(to):  # defence in depth; OutboundGuard decided already
            raise PermissionError("recipient not in ALLOWLIST_EMAILS")
        msg = self.build_message(email)
        with self._smtp() as conn:
            conn.login(self._s.mail_user, self._s.mail_password.get_secret_value())
            refused = conn.send_message(msg, from_addr=self._s.mail_user, to_addrs=[to])
        if refused:
            raise RuntimeError("SMTP server refused the recipient")
        log.info("smtp sent", extra={"fields": {"event": "smtp_sent", "task_id": email.task_id}})
        return str(msg["Message-ID"])

    # --- receiving -----------------------------------------------------------------------

    def _imap(self) -> _ReadOnlyImap:
        conn = self._imap_cls(self._s.imap_host, timeout=NET_TIMEOUT_S, ssl_context=ssl.create_default_context())
        ro = _ReadOnlyImap(conn)
        try:
            ro.login(self._s.mail_user, self._s.mail_password.get_secret_value())
        except Exception:
            ro.logout()
            raise
        return ro

    def _allowed(self) -> EffectiveAllowList:
        """v0.23: the EFFECTIVE allow-list, read live (engine/allowlist.py), not the startup .env copy."""
        with Session(self._engine) as s:
            return effective_allowlist(s, self._s)

    def _senders(self, allowed: EffectiveAllowList) -> list[str]:
        """Allow-listed addresses we search for: never ourselves, never odd characters."""
        me = self._s.mail_user
        return sorted(a for a in allowed.emails if a != me and _SAFE_SEARCH_VALUE.match(a))

    def fetch_new(self) -> list[InboundEmail]:
        allowed = self._allowed()
        senders = self._senders(allowed)
        if not senders:
            return []
        stats = {"scanned": 0, "accepted": 0, "ignored": 0}
        out: list[InboundEmail] = []
        conn = self._imap()
        try:
            validity, uidnext = conn.examine(self._folder)
            last = self._start_uid(conn, validity, uidnext)
            if last is None:
                return []
            raw = conn.uid("SEARCH", f"UID {last + 1}:*", _from_any(senders))
            uids = sorted(u for u in (int(x) for x in (raw[0] or b"").split()) if u > last)  # n:* quirk
            for batch in _chunks(uids, FETCH_BATCH):
                headers = _parse_fetch(conn.uid("FETCH", ",".join(map(str, batch)), _HEADER_ITEM))
                for uid in batch:
                    stats["scanned"] += 1
                    size, header_bytes = headers.get(uid, (None, b""))
                    inbound = self._accept(conn, uid, validity, size, header_bytes, allowed)
                    # False: another process (UI button vs agent loop) stored it first
                    if self._commit(uid, validity, inbound) and inbound is not None:
                        stats["accepted"] += 1
                        out.append(inbound)
                    else:
                        stats["ignored"] += 1
        finally:
            conn.logout()
        log.info("mailbox polled", extra={"fields": {"event": "mailbox_poll", **stats}})
        return out

    def _start_uid(self, conn: _ReadOnlyImap, validity: int, uidnext: int | None) -> int | None:
        """Last UID already looked at; None on the very first poll (cursor just created).

        WHY start at the current end on first use: mail already in the folder predates
        this database (old test runs) and must not be acted on as fresh replies.
        """
        with Session(self._engine) as s, s.begin():
            cur = s.get(MailboxCursor, self._folder)
            sim = to_naive_utc(self._clock.now())
            if cur is None:
                if uidnext is None:
                    found = conn.uid("SEARCH", "ALL")
                    uidnext = max((int(x) for x in (found[0] or b"").split()), default=0) + 1
                s.add(MailboxCursor(folder=self._folder, uidvalidity=validity, last_uid=uidnext - 1,
                                    updated_utc=utcnow_naive()))
                record_event(s, actor="agent", event_type="mailbox_cursor_started", sim_utc=sim,
                             entity_type="control", entity_id="mailbox",
                             after={"uidvalidity": validity, "last_uid": uidnext - 1},
                             reason="first poll of IMAP_FOLDER: mail already there is not processed")
                return None
            if cur.uidvalidity != validity:
                # The server renumbered the folder: rescan it. Message-IDs already stored are skipped.
                record_event(s, actor="agent", event_type="mailbox_cursor_reset", sim_utc=sim,
                             entity_type="control", entity_id="mailbox",
                             before={"uidvalidity": cur.uidvalidity, "last_uid": cur.last_uid},
                             after={"uidvalidity": validity, "last_uid": 0}, reason="UIDVALIDITY changed")
                cur.uidvalidity, cur.last_uid, cur.updated_utc = validity, 0, utcnow_naive()
            return cur.last_uid

    def _accept(self, conn: _ReadOnlyImap, uid: int, validity: int, size: int | None,
                header_bytes: bytes, allowed: EffectiveAllowList) -> InboundEmail | None:
        """Exact checks on the headers; the body is fetched only for accepted, non-automatic mail."""
        try:
            h = message_from_bytes(header_bytes, policy=default_policy)
            sender = parseaddr(str(h.get("From", "")))[1].strip().lower()
            subject = clean_header(str(h.get("Subject", "")))
        except Exception:  # noqa: BLE001 - malformed headers: not processed
            return None
        if not sender or sender == self._s.mail_user or not allowed.contains(sender):
            return None
        task_id = extract_task_tag(subject)
        if task_id is None:
            return None
        mid = clean_header(str(h.get("Message-ID", ""))) or f"<imap-{validity}-{uid}@{self.name}.cutover>"
        with Session(self._engine) as s:
            if s.scalar(select(Message.id).where(Message.message_id == mid)) is not None:
                return None  # already stored (e.g. after a UIDVALIDITY rescan)

        auto_kind = classify_auto(h)
        spf, dkim = parse_auth_results(h, self._s.imap_authserv_id)
        body = ""
        if auto_kind is None:  # automatic mail never reaches the LLM: its body is not even fetched
            if size is not None and size > MAX_BODY_BYTES:
                body = f"(message of {size} bytes is too large to be read automatically)"
            else:
                full = _parse_fetch(conn.uid("FETCH", str(uid), "(BODY.PEEK[])")).get(uid, (None, b""))[1]
                body = clean_body(extract_text(message_from_bytes(full, policy=default_policy)))
        in_reply_to = clean_header(str(h.get("In-Reply-To", ""))) or None
        return InboundEmail(message_id=mid, from_addr=sender, to_addr=self._s.mail_user, subject=subject,
                            body=body, received=utcnow_naive(), task_id=task_id, in_reply_to=in_reply_to,
                            auto_submitted=auto_kind is not None, auto_kind=auto_kind, spf=spf, dkim=dkim)

    def _commit(self, uid: int, validity: int, e: InboundEmail | None) -> bool:
        """Store the accepted message and move the cursor in ONE transaction.

        False if the Message-ID was stored by another process in the meantime (unique key):
        then only the cursor moves, and the message is not handed out a second time.
        With e=None only the cursor moves (always True)."""
        try:
            self._store(uid, validity, e)
            return True
        except IntegrityError:
            if e is None:
                raise
            self._store(uid, validity, None)
            return False

    def _store(self, uid: int, validity: int, e: InboundEmail | None) -> None:
        with Session(self._engine) as s, s.begin():
            if e is not None:
                s.add(Message(direction="in", provider=self.name, message_id=e.message_id, in_reply_to=e.in_reply_to,
                              from_addr=e.from_addr, to_addr=e.to_addr, subject=e.subject, body=e.body,
                              task_id=e.task_id, auto_submitted=e.auto_submitted, auto_kind=e.auto_kind,
                              spf=e.spf, dkim=e.dkim, fetched=True, real_utc=e.received,
                              sim_utc=to_naive_utc(self._clock.now())))
            cur = s.get(MailboxCursor, self._folder)
            if cur is not None and cur.uidvalidity == validity and uid > cur.last_uid:
                cur.last_uid, cur.updated_utc = uid, utcnow_naive()

    # --- self-test (tools/test_mailbox) ------------------------------------------------------

    def find_by_message_id(self, message_id: str) -> InboundEmail | None:
        """Look up ONE message in IMAP_FOLDER by Message-ID, read-only. Stores nothing and
        does not move the cursor: only for the mailbox self-test."""
        if not _SAFE_SEARCH_VALUE.match(message_id):
            raise ValueError("unexpected characters in Message-ID")
        conn = self._imap()
        try:
            conn.examine(self._folder)
            raw = conn.uid("SEARCH", "HEADER", "Message-ID", _quote(message_id))
            uids = [int(x) for x in (raw[0] or b"").split()]
            if not uids:
                return None
            _, header_bytes = _parse_fetch(conn.uid("FETCH", str(uids[-1]), _HEADER_ITEM)).get(uids[-1], (None, b""))
        finally:
            conn.logout()
        h: MimeMessage = message_from_bytes(header_bytes, policy=default_policy)
        spf, dkim = parse_auth_results(h, self._s.imap_authserv_id)
        auto_kind = classify_auto(h)
        subject = clean_header(str(h.get("Subject", "")))
        return InboundEmail(message_id=message_id, from_addr=parseaddr(str(h.get("From", "")))[1].lower(),
                            to_addr=self._s.mail_user, subject=subject, body="", received=utcnow_naive(),
                            task_id=extract_task_tag(subject), auto_submitted=auto_kind is not None,
                            auto_kind=auto_kind, spf=spf, dkim=dkim)
