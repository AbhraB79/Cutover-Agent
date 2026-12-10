"""v0.23 effective allow-list: ONE function, nothing changes without an upload, every reader uses it."""

import ast
import json
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.db import AllowlistEntry, AllowlistUpload, Event
from cutover.engine import allowlist as al
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token
from cutover.engine.outbound_guard import OutboundGuard, Verdict
from test_allowlist_parse import xlsx
from test_notifier import NOW, OUTSIDER, T1, T2, base_settings, engine, notif, run  # noqa: F401 - fixture
from plan_helpers import FixedClock

SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"
PW = "admin-pw"
ADMIN = AdminActor(token=admin_token(PW))


def settings(**kw):
    return base_settings(admin_password=SecretStr(PW), cutover_manager_email=T2, **kw)


def upload(engine, addresses, *, ack=False, s_=None):
    s_ = s_ or settings()
    parsed = al.parse_upload(xlsx([["Email"]] + [[a] for a in addresses]), "list.xlsx")
    with Session(engine) as s, s.begin():
        preview = al.build_preview(s, s_, parsed)
        return al.apply_upload(s, ADMIN, s_, preview, acknowledged_cm_missing=ack).id


# --- nothing configured = exactly as before -------------------------------------------------------


def test_without_an_upload_the_env_list_is_used_and_settings_are_the_same_object(engine):
    base = settings()
    with Session(engine) as s:
        eff = al.effective_allowlist(s, base)
        assert eff.source == al.SOURCE_ENV and eff.emails == frozenset(base.allowlist_emails)
        assert al.resolve_settings(s, base) is base


def test_empty_env_list_sends_nothing(engine):
    rep = run(engine, base_settings().model_copy(update={"allowlist_emails": []}))
    assert rep.sent == [] and {t for t, _ in rep.skipped} >= {"A", "C"}


# --- upload, revert, preview ----------------------------------------------------------------------


def test_upload_becomes_the_effective_list_and_revert_restores_env(engine):
    base = settings()
    uid = upload(engine, [T2, OUTSIDER])
    with Session(engine) as s:
        eff = al.effective_allowlist(s, base)
        assert eff.source == al.SOURCE_ADMIN and eff.emails == {T2, OUTSIDER} and eff.upload_id == uid
        resolved = al.resolve_settings(s, base)
        assert resolved is not base and resolved.allowlist_emails == sorted([T2, OUTSIDER])
        assert base.allowlist_emails == [T1, T2]  # the base object is never changed
    with Session(engine) as s, s.begin():
        assert al.revert_to_env(s, ADMIN, base) is not None
    with Session(engine) as s, s.begin():
        assert al.revert_to_env(s, ADMIN, base) is None  # already .env: no-op
        assert al.resolve_settings(s, base) is base
        assert s.scalars(select(AllowlistEntry)).all() == []
        assert [h.action for h in al.history(s)] == ["revert_to_env", "replace"]


def test_preview_reads_only_and_reports_added_removed_and_people(engine):
    base = settings()
    parsed = al.parse_upload(xlsx([["Email"], [T2], ["new@example.com"], ["bad"], [T2.upper()]]), "l.xlsx")
    with Session(engine) as s:
        p = al.build_preview(s, base, parsed)
        assert s.scalars(select(AllowlistUpload)).all() == []
    assert p.added == ("new@example.com",) and p.removed == (T1,)
    assert p.current_source == al.SOURCE_ENV and p.version == 0 and not p.cutover_manager_missing
    assert T1 in p.people_missing and OUTSIDER in p.people_missing and T2 not in p.people_missing
    assert p.parsed.duplicates == 1 and len(p.parsed.invalid) == 1


def test_zero_valid_upload_is_refused(engine):
    base = settings()
    parsed = al.parse_upload(xlsx([["Email"], ["bad"]]), "l.xlsx")
    with Session(engine) as s:
        p = al.build_preview(s, base, parsed)
        with pytest.raises(al.AllowlistError):
            al.apply_upload(s, ADMIN, base, p)


def test_cutover_manager_missing_needs_acknowledgement(engine):
    base = settings()
    parsed = al.parse_upload(xlsx([["Email"], [T1]]), "l.xlsx")
    with Session(engine) as s, s.begin():
        p = al.build_preview(s, base, parsed)
        assert p.cutover_manager_missing
        with pytest.raises(al.AllowlistError, match="Cutover Manager"):
            al.apply_upload(s, ADMIN, base, p)
        al.apply_upload(s, ADMIN, base, p, acknowledged_cm_missing=True)


def test_stale_preview_is_refused(engine):
    base = settings()
    parsed = al.parse_upload(xlsx([["Email"], [T1], [T2]]), "l.xlsx")
    with Session(engine) as s:
        stale = al.build_preview(s, base, parsed)
    upload(engine, [T2])
    with Session(engine) as s:
        with pytest.raises(al.AllowlistError, match="changed since"):
            al.apply_upload(s, ADMIN, base, stale)


def test_admin_only(engine):
    base = settings()
    parsed = al.parse_upload(xlsx([["Email"], [T2]]), "l.xlsx")
    with Session(engine) as s:
        p = al.build_preview(s, base, parsed)
        for bad in (None, AdminActor(token="forged"), AdminActor(token=admin_token("old"))):
            with pytest.raises(AdminAccessError):
                al.apply_upload(s, bad, base, p)
            with pytest.raises(AdminAccessError):
                al.revert_to_env(s, bad, base)
    with pytest.raises(AdminAccessError):  # ADMIN_PASSWORD empty: locked even with a well-formed actor
        with Session(engine) as s:
            al.apply_upload(s, AdminActor(token=admin_token("")), base_settings(), p)


def test_history_and_audit_hold_counts_and_uploader_never_addresses(engine):
    upload(engine, [T2, OUTSIDER, "z@example.com"])
    with Session(engine) as s, s.begin():
        al.revert_to_env(s, ADMIN, settings())
    with Session(engine) as s:
        evs = s.scalars(select(Event).where(Event.event_type.in_(["allowlist_replaced", "allowlist_reverted"]))
                        ).all()
        rows = al.history(s)
    assert [e.event_type for e in evs] == ["allowlist_replaced", "allowlist_reverted"]
    for e in evs:
        assert e.actor == "ui:Admin"
        assert "@" not in (e.before_json or "") + (e.after_json or "") + (e.reason or "")
    after = json.loads(evs[0].after_json)
    assert (after["count"], after["added"], after["removed"]) == (3, 2, 1)
    up = rows[1]
    assert (up.uploaded_by, up.valid_count, up.added_count, up.removed_count, up.total_after) == \
        ("ui:Admin", 3, 2, 1, 3)


# --- the readers ----------------------------------------------------------------------------------


def test_notifier_uses_the_uploaded_list_and_keeps_skip_then_upgrade(engine):
    """Assignees not on the list: skipped as today; sent once an upload adds the address."""
    rep = run(engine, settings())
    assert rep.sent == ["A"] and [t for t, _ in rep.skipped] == ["C"]
    upload(engine, [T1, T2, OUTSIDER])
    rep = run(engine, settings())  # the base .env settings: the guard reads the live list
    assert rep.sent == ["C"] and notif(engine, "C").state == "sent"


def test_guard_refuses_at_send_time_after_an_upload_removes_the_address(engine):
    clock = FixedClock(NOW)
    guard = OutboundGuard(settings(), clock)
    with Session(engine) as s:
        assert guard.check_reserve(s, is_real=False, recipient=T1).verdict == Verdict.SEND
    upload(engine, [T2])
    with Session(engine) as s:
        assert guard.check_at_send(s, is_real=False, recipients=[T1]) is not None
        assert guard.check_reserve(s, is_real=False, recipient=T1).verdict == Verdict.SKIP
        assert guard.check_at_send(s, is_real=False, recipients=[T2]) is None


def test_agent_tick_resolves_the_effective_list(engine, monkeypatch):
    from cutover.agent import main

    seen = []
    monkeypatch.setattr(main, "run_step", lambda e, c, name, step: seen.append(name))
    monkeypatch.setattr(main, "_tick_settings", lambda e, b: seen.append(("resolved", b)) or b)
    main.tick(engine, FixedClock(NOW), settings(), 1)
    assert seen[0][0] == "resolved"


def test_tick_settings_fail_closed_when_unreadable(engine, monkeypatch):
    from cutover.agent import main

    def boom(s, base):
        raise RuntimeError("db busy")

    monkeypatch.setattr(main, "resolve_settings", boom)
    assert main._tick_settings(engine, settings()).allowlist_emails == []


def test_imap_adapter_reads_the_effective_list(engine):
    from cutover.adapters.mail_imap_smtp import ImapSmtpMailProvider

    s_ = settings(mail_user="me@example.com", mail_password=SecretStr("pw"))
    p = ImapSmtpMailProvider(s_, engine, FixedClock(NOW))
    assert p._allowed().emails == {T1, T2}
    upload(engine, [OUTSIDER, T2])
    assert p._allowed().emails == {OUTSIDER, T2}
    with pytest.raises(PermissionError):
        from cutover.adapters.mail_base import OutboundEmail
        p.send(OutboundEmail(to=T1, subject="x", body="y", task_id="A"))


# --- static guarantees ----------------------------------------------------------------------------

ALLOWLIST_READERS = {"config.py", "engine/allowlist.py", "engine/outbound_guard.py"}


def test_allowlist_emails_is_read_only_through_the_one_function():
    """`.allowlist_emails` is read only by Settings itself, engine/allowlist.py (THE function) and
    outbound_guard.is_allowlisted (on settings from resolve_settings)."""
    found = set()
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("migrations/"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "allowlist_emails":
                found.add(rel)
    assert found <= ALLOWLIST_READERS, found - ALLOWLIST_READERS
    src = (SRC / "engine/outbound_guard.py").read_text(encoding="utf-8")
    assert src.count(".allowlist_emails") == 1


def test_ui_pages_take_settings_from_runtime_settings():
    for path in (SRC / "ui").rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel in ("ui/common.py", "ui/guard.py"):
            continue
        assert "get_settings(" not in path.read_text(encoding="utf-8"), rel

