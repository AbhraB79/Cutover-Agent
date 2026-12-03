"""Phase 9 OutboundGuard: no message leaves without the send-time check, and every
provider declares is_real explicitly."""

import ast
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider
from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_base import MailProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.db import ChatPost, Message, Notification, set_paused
from cutover.engine.outbound_guard import OutboundGuard
from test_overdue_chat import env as chat_env  # noqa: F401 - fixture
from test_overdue_chat import run as chat_run
from test_overdue_chat import settings as chat_settings
from test_followup_runner import at

SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"
PROVIDER_CALLS = {"send", "create_chat", "post_message"}
ALLOWED = {("engine/notifier.py", "deliver"), ("engine/overdue_chat.py", "_post")}


def _calls():
    """(file, enclosing function, method) for every .send/.create_chat/.post_message call in src/."""
    out = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in PROVIDER_CALLS):
                    out.append((path.relative_to(SRC).as_posix(), fn.name, node.func.attr))
    return out


def test_only_guarded_functions_call_a_provider():
    calls = {(f, fn) for f, fn, _ in _calls()
             if not f.startswith("adapters/")}  # adapters implement send, they do not call it
    assert calls == ALLOWED, calls


def test_guarded_functions_check_before_the_provider_call():
    for rel, fname in ALLOWED:
        src = (SRC / rel).read_text(encoding="utf-8")
        fn = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == fname)
        body = ast.get_source_segment(src, fn)
        guard = body.index("check_at_send(")
        first_call = min(body.index(f".{m}(") for m in PROVIDER_CALLS if f".{m}(" in body)
        assert guard < first_call, rel


def test_every_provider_must_declare_is_real():
    with pytest.raises(TypeError, match="is_real"):
        class Forgetful(MailProvider):  # noqa: F841
            def send(self, email): ...
            def fetch_new(self): ...
    with pytest.raises(TypeError, match="is_real"):
        class ForgetfulChat(ChatProvider):  # noqa: F841
            def create_chat(self, chat): ...
            def post_message(self, chat_id, body): ...
    assert MockMailProvider.is_real is False and MockChatProvider.is_real is False


def test_pause_between_reserve_and_send_stops_the_email(chat_env, monkeypatch):  # noqa: F811
    """The Cutover Manager pauses after the row is reserved but before the provider is called."""
    engine, clock, _, _ = chat_env
    real_check = OutboundGuard.check_at_send

    def pause_then_check(self, s, **kw):
        set_paused(s, True, actor="manager", reason="stop now", sim_utc=at(10).replace(tzinfo=None))
        return real_check(self, s, **kw)

    monkeypatch.setattr(OutboundGuard, "check_at_send", pause_then_check)
    from cutover.engine.followups import process_followups

    clock.dt = at(10, 20)
    rep = process_followups(engine, MockMailProvider(engine, clock), chat_settings(), clock)
    with Session(engine) as s:
        sent = s.scalars(select(Message).where(Message.direction == "out", Message.subject.contains("Reminder"))).all()
        n = s.scalars(select(Notification).where(Notification.kind == "reminder")).first()
    assert sent == [] and n.state == "skipped" and "global pause" in n.reason and rep.notify.paused


def test_pause_between_reserve_and_post_stops_the_chat(chat_env, monkeypatch):  # noqa: F811
    engine, clock, _, _ = chat_env
    real_check = OutboundGuard.check_at_send

    def pause_then_check(self, s, **kw):
        set_paused(s, True, actor="manager", reason="stop now", sim_utc=at(10).replace(tzinfo=None))
        return real_check(self, s, **kw)

    monkeypatch.setattr(OutboundGuard, "check_at_send", pause_then_check)
    rep = chat_run(chat_env, at(10, 31))
    assert rep.posted == [] and rep.paused
    with Session(engine) as s:
        assert {p.state for p in s.scalars(select(ChatPost))} == {"skipped"}
