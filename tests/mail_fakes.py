"""Fake smtplib / imaplib for the SMTP/IMAP adapter tests. Nothing touches the network.

FakeSmtp records every connection and message. FakeImapServer holds folders of raw
messages and records every IMAP command, so tests can prove what was (not) fetched and
that nothing could change the mailbox.
"""

from __future__ import annotations

import re
from email.message import EmailMessage
from email.utils import make_msgid


class FakeSmtp:
    """Use .ssl_cls / .plain_cls as smtp_ssl_cls / smtp_cls."""

    def __init__(self, *, refuse: bool = False, starttls_error: Exception | None = None,
                 login_error: Exception | None = None) -> None:
        self.connections: list[dict] = []
        self.sent: list[tuple[EmailMessage, str, list[str]]] = []
        self.calls: list[str] = []
        self.on_send = None
        self._refuse, self._starttls_error, self._login_error = refuse, starttls_error, login_error
        rec = self

        class _Conn:
            def __init__(self, host, port, timeout=None, context=None, *, tls: str):
                rec.connections.append({"host": host, "port": port, "timeout": timeout, "context": context,
                                        "tls": tls})
                rec.calls.append(f"connect:{tls}")

            def ehlo(self):
                rec.calls.append("ehlo")

            def starttls(self, context=None):
                rec.calls.append("starttls")
                if rec._starttls_error:
                    raise rec._starttls_error
                assert context is not None

            def login(self, user, password):
                rec.calls.append("login")
                rec.login = (user, password)
                if rec._login_error:
                    raise rec._login_error

            def send_message(self, msg, from_addr=None, to_addrs=None):
                rec.calls.append("send")
                rec.sent.append((msg, from_addr, list(to_addrs)))
                if rec.on_send is not None:  # e.g. "the Gmail filter put it into the folder"
                    rec.on_send(msg)
                return {to_addrs[0]: (550, b"no")} if rec._refuse else {}

            def close(self):
                rec.calls.append("close")

            def quit(self):
                rec.calls.append("quit")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.quit()

        class _Ssl(_Conn):
            def __init__(self, host, port, timeout=None, context=None):
                assert context is not None, "implicit TLS needs an SSL context"
                super().__init__(host, port, timeout, context, tls="ssl")

        class _Plain(_Conn):
            def __init__(self, host, port, timeout=None):
                super().__init__(host, port, timeout, tls="plain")

        self.ssl_cls, self.plain_cls = _Ssl, _Plain


def raw_mail(frm: str, subject: str, body: str = "Done.", *, headers: dict[str, str] | None = None,
             message_id: str | None = None, auth: str | None = "mx.google.com; spf=pass smtp.mailfrom={dom}; "
                                                               "dkim=pass header.d={dom}") -> bytes:
    m = EmailMessage()
    if auth:
        m["Authentication-Results"] = auth.format(dom=frm.rpartition("@")[2])
    m["From"] = frm
    m["To"] = "me@gmail.com"
    m["Subject"] = subject
    m["Message-ID"] = message_id or make_msgid(domain="test")
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    return m.as_bytes()


_HDR_FIELDS = re.compile(r"HEADER\.FIELDS \(([^)]*)\)", re.I)


def _headers_only(raw: bytes, fields: set[str]) -> bytes:
    head = raw.replace(b"\r\n", b"\n").split(b"\n\n", 1)[0]
    out, keep = [], False
    for line in head.split(b"\n"):
        if line[:1] in (b" ", b"\t"):
            if keep:
                out.append(line)
            continue
        keep = line.split(b":", 1)[0].decode().strip().upper() in fields
        if keep:
            out.append(line)
    return b"\r\n".join(out) + b"\r\n\r\n"


class FakeImapServer:
    """Folders of (uid, raw bytes). .factory is passed as imap_cls."""

    def __init__(self, folders: dict[str, list[bytes]] | None = None, uidvalidity: int = 7,
                 send_uidnext: bool = True) -> None:
        self.folders: dict[str, list[tuple[int, bytes]]] = {}
        self.uidvalidity, self.send_uidnext = uidvalidity, send_uidnext
        self.commands: list[tuple] = []
        self.selects: list[tuple[str, bool]] = []
        self.header_fetched: list[int] = []
        self.body_fetched: list[int] = []
        self.connections = 0
        self.logins: list[tuple[str, str]] = []
        for folder, mails in (folders or {}).items():
            self.folders.setdefault(folder, [])
            for raw in mails:
                self.add(folder, raw)

    def add(self, folder: str, raw: bytes) -> int:
        mails = self.folders.setdefault(folder, [])
        uid = self.uidnext(folder)  # UIDs are per folder in IMAP
        mails.append((uid, raw))
        return uid

    def uidnext(self, folder: str) -> int:
        mails = self.folders.get(folder, [])
        return (mails[-1][0] + 1) if mails else 1

    def factory(self, host, timeout=None, ssl_context=None):  # noqa: ANN001
        assert ssl_context is not None and timeout
        self.connections += 1
        return _FakeImapConn(self)


class _FakeImapConn:
    def __init__(self, server: FakeImapServer) -> None:
        self.s = server
        self.folder: str | None = None

    def login(self, user, password):
        self.s.commands.append(("LOGIN", user))
        self.s.logins.append((user, password))
        return "OK", [b"ok"]

    def select(self, mailbox="INBOX", readonly=False):
        name = mailbox.strip('"')
        self.s.commands.append(("SELECT" if not readonly else "EXAMINE", name))
        self.s.selects.append((name, readonly))
        if name not in self.s.folders:
            return "NO", [b"no such folder"]
        self.folder = name
        return "OK", [str(len(self.s.folders[name])).encode()]

    def response(self, code):
        if code == "UIDVALIDITY":
            return code, [str(self.s.uidvalidity).encode()]
        if code == "UIDNEXT" and self.s.send_uidnext:
            return code, [str(self.s.uidnext(self.folder)).encode()]
        return code, [None]

    def _mails(self):
        return self.s.folders.get(self.folder, [])

    def uid(self, command, *args):
        self.s.commands.append(("UID", command.upper(), *args))
        cmd = command.upper()
        if cmd == "SEARCH":
            return "OK", [" ".join(str(u) for u in self._search(" ".join(args))).encode()]
        if cmd == "FETCH":
            uids = {int(x) for x in args[0].split(",")}
            item = args[1]
            data = []
            for uid, raw in self._mails():
                if uid not in uids:
                    continue
                m = _HDR_FIELDS.search(item)
                if m:
                    self.s.header_fetched.append(uid)
                    payload = _headers_only(raw, {f.upper() for f in m.group(1).split()})
                    meta = f"{uid} (UID {uid} RFC822.SIZE {len(raw)} BODY[HEADER] {{{len(payload)}}}".encode()
                else:
                    self.s.body_fetched.append(uid)
                    payload = raw
                    meta = f"{uid} (UID {uid} BODY[] {{{len(payload)}}}".encode()
                data += [(meta, payload), b")"]
            return "OK", data
        return "OK", [None]  # STORE / COPY / ... would "succeed" here: the adapter must never send them

    def _search(self, criteria: str) -> list[int]:
        mails = self._mails()
        if criteria.strip() == "ALL":
            return [u for u, _ in mails]
        m = re.search(r"HEADER Message-ID \"([^\"]+)\"", criteria)
        if m:
            return [u for u, raw in mails if m.group(1).encode() in raw]
        start = int(re.search(r"UID (\d+):\*", criteria).group(1))
        froms = [f.lower() for f in re.findall(r'FROM "([^"]+)"', criteria)]
        hits = []
        for uid, raw in mails:
            frm = re.search(rb"^From: (.*)$", raw, re.M | re.I).group(1).decode().lower()
            if uid >= start and any(f in frm for f in froms):  # IMAP FROM is a substring match
                hits.append(uid)
        if not hits and mails and start > mails[-1][0]:
            hits = [mails[-1][0]]  # RFC 3501 quirk: n:* always includes the highest UID
        return hits

    def logout(self):
        self.s.commands.append(("LOGOUT",))
        return "BYE", [b""]
