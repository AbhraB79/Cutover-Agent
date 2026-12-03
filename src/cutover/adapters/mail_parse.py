"""Pure helpers for real inbound mail (Phase 3b). No I/O, so every rule is unit-tested.

- parse_auth_results(): SPF/DKIM verdicts from OUR receiving server only.
- classify_auto(): person, out-of-office auto-reply, or other automatic mail.
- extract_text() + clean_body(): the reply text a person actually wrote, capped, so
  quoted history (our own email, with its [CUT:] tag and task text) and signatures never
  reach the interpreter.

WHY only the topmost Authentication-Results header, and only with our authserv-id:
anyone can put "Authentication-Results: mx.google.com; spf=pass; dkim=pass" into a
mail they send. The receiving server prepends its own header at the top; anything
below it came from the sender and is not trusted (RFC 8601 section 5).
"""

from __future__ import annotations

import html
import re
from email.message import Message
from email.utils import parseaddr
from html.parser import HTMLParser

BODY_CAP = 4000
AUTO_REPLY, AUTO_GENERATED = "auto_reply", "auto_generated"

# --- Authentication-Results ------------------------------------------------------------

_RESULT_RE = re.compile(r"\b(spf|dkim)\s*=\s*([a-z]+)", re.I)
_DKIM_DOMAIN_RE = re.compile(r"header\.(?:d|i)\s*=\s*@?([^\s;]+)", re.I)


def _domain(addr: str) -> str:
    return parseaddr(addr)[1].rpartition("@")[2].strip().lower()


def _aligned(dkim_domain: str, from_domain: str) -> bool:
    """DKIM signer is the From domain or its parent (relaxed alignment, DMARC style)."""
    d = dkim_domain.strip().lower().lstrip("@").rpartition("@")[2]
    return bool(d) and (from_domain == d or from_domain.endswith("." + d))


def parse_auth_results(msg: Message, authserv_id: str) -> tuple[str | None, str | None]:
    """(spf, dkim) as 'pass' / 'fail' / ... from the trusted header; (None, None) if absent.

    DKIM counts as 'pass' only when a passing signature is aligned with the From domain:
    a valid signature by some other domain says nothing about the sender.
    """
    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return None, None
    top = " ".join(str(headers[0]).split())
    serv, _, rest = top.partition(";")
    serv_tokens = serv.split()  # "mx.google.com" or "mx.google.com 1" (optional version)
    if not serv_tokens or serv_tokens[0].lower() != authserv_id.strip().lower():
        return None, None
    from_domain = _domain(str(msg.get("From", "")))
    spf: str | None = None
    dkim_results: list[str] = []
    for clause in rest.split(";"):
        m = _RESULT_RE.search(clause)
        if not m:
            continue
        method, result = m.group(1).lower(), m.group(2).lower()
        if method == "spf" and spf is None:
            spf = result
        elif method == "dkim":
            dom = _DKIM_DOMAIN_RE.search(clause)
            if result == "pass" and not (dom and _aligned(dom.group(1), from_domain)):
                result = "unaligned"
            dkim_results.append(result)
    dkim = "pass" if "pass" in dkim_results else (dkim_results[0] if dkim_results else None)
    return spf, dkim


# --- automatic mail ------------------------------------------------------------------------


def classify_auto(msg: Message) -> str | None:
    """None for mail a person wrote; AUTO_REPLY for out-of-office; AUTO_GENERATED otherwise.

    RFC 3834 Auto-Submitted is the standard; X-Autoreply / X-Autorespond and
    Precedence are what older responders send instead.
    """
    raw = re.sub(r"\([^)]*\)", " ", str(msg.get("Auto-Submitted", "")))  # drop RFC 5322 comments
    value = raw.split(";")[0].strip().lower()
    if value and value != "no":
        return AUTO_REPLY if value == "auto-replied" else AUTO_GENERATED
    if msg.get("X-Autoreply") is not None or msg.get("X-Autorespond") is not None:
        return AUTO_REPLY
    precedence = str(msg.get("Precedence", "")).strip().lower()
    if precedence == "auto_reply":
        return AUTO_REPLY
    if precedence in ("bulk", "junk", "list"):
        return AUTO_GENERATED
    return None


# --- body text ---------------------------------------------------------------------------


class _Text(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "blockquote", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._quote = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in ("script", "style", "head"):
            self._skip += 1
        if tag == "blockquote":  # quoted history in HTML mail
            self._quote += 1
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1
        if tag == "blockquote" and self._quote:
            self._quote -= 1
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and not self._quote:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    p = _Text()
    p.feed(markup)
    p.close()
    return html.unescape("".join(p.parts))


def extract_text(msg: Message) -> str:
    """The first text/plain part that is not an attachment; else the first HTML part as text."""
    plain = htm = None
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            text = part.get_content()
        except (LookupError, ValueError, AssertionError):  # unknown charset etc.
            raw = part.get_payload(decode=True) or b""
            text = raw.decode("utf-8", errors="replace")
        if ctype == "text/plain" and plain is None:
            plain = text
        elif ctype == "text/html" and htm is None:
            htm = text
    if plain is not None:
        return plain
    return html_to_text(htm) if htm is not None else ""


# A line that starts quoted history: everything from here on is not the reply.
_HISTORY_START = [
    re.compile(r"^On\b.{0,300}\bwrote:\s*$", re.I),             # Gmail / Apple
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.I),     # Outlook (old)
    re.compile(r"^-{2,}\s*Forwarded message\s*-{2,}", re.I),
    re.compile(r"^_{8,}\s*$"),                                  # Outlook separator line
]
_OUTLOOK_FROM = re.compile(r"^\*?From:\*?\s", re.I)
_OUTLOOK_NEXT = re.compile(r"^\*?(Sent|Date|To|Subject):\*?\s", re.I)
# Signature starts: the standard "-- " delimiter and the usual mobile footers.
_SIGNATURE_START = [
    re.compile(r"^--\s*$"),
    re.compile(r"^Sent from my\b", re.I),
    re.compile(r"^Get Outlook for\b", re.I),
    re.compile(r"^Sent from (Outlook|Mail|Yahoo Mail)\b", re.I),
]


def _history_starts(lines: list[str], i: int) -> bool:
    line = lines[i].strip()
    if any(p.match(line) for p in _HISTORY_START):
        return True
    # Gmail wraps long "On ... <addr>" lines: "wrote:" alone on the next line.
    if line.lower().startswith("on ") and i + 1 < len(lines) and lines[i + 1].strip().lower() == "wrote:":
        return True
    # Outlook header block: "From: ..." followed within 3 lines by Sent:/Date:/To:/Subject:
    if _OUTLOOK_FROM.match(line):
        return any(_OUTLOOK_NEXT.match(nxt.strip()) for nxt in lines[i + 1:i + 4])
    return False


def clean_body(text: str, cap: int = BODY_CAP) -> str:
    """Only what the sender wrote: no quoted history, no '>' lines, no signature, capped."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if _history_starts(lines, i) or any(p.match(stripped) for p in _SIGNATURE_START):
            break
        if stripped.startswith(">"):
            continue
        kept.append(line.rstrip())
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return out[:cap]
