"""v0.23 Admin access: separate ADMIN_PASSWORD, fail closed, re-verified server side."""

import ast
from pathlib import Path

import pytest
from pydantic import SecretStr

from cutover.config import Settings
from cutover.engine.access import Principal, Role
from cutover.engine.admin_access import (
    ADMIN_VIEWER,
    AdminAccessError,
    AdminActor,
    admin_token,
    check_password,
    require_admin,
    verify_token,
)
from cutover.ui.guard import unlock_token

SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"
PW = "admin-pw-123"


def _settings(pw: str = PW, ui_pw: str = "cm-pw") -> Settings:
    return Settings(admin_password=SecretStr(pw), ui_admin_password=SecretStr(ui_pw))


def test_admin_is_not_a_plan_role():
    assert ADMIN_VIEWER not in {r.value for r in Role}


def test_empty_admin_password_fails_closed():
    s = _settings(pw="")
    assert check_password("", s) is None and check_password("anything", s) is None
    assert verify_token(admin_token(""), s) is None
    with pytest.raises(AdminAccessError):
        require_admin(AdminActor(token=admin_token("")), s)


def test_correct_password_gives_a_verified_actor():
    s = _settings()
    token = check_password(PW, s)
    assert token and require_admin(verify_token(token, s), s).audit_actor == "ui:Admin"
    assert check_password("wrong", s) is None


def test_cutover_manager_and_admin_tokens_never_cross_even_with_equal_passwords():
    s = _settings(pw="same", ui_pw="same")
    assert unlock_token("same") != admin_token("same")
    assert verify_token(unlock_token("same"), s) is None


def test_forged_or_stale_actor_and_plan_principals_are_refused():
    s = _settings()
    for bad in (None, Principal(Role.CUTOVER_MANAGER), Principal(Role.LEADERSHIP), "Admin",
                AdminActor(token="forged"), AdminActor(token=admin_token("old-password"))):
        with pytest.raises(AdminAccessError):
            require_admin(bad, s)


def test_actor_repr_never_shows_the_token():
    assert admin_token(PW) not in repr(AdminActor(token=admin_token(PW)))


ADMIN_WRITERS = {
    "engine/client_settings.py": {"set_value", "clear_value"},
    "adapters/secret_store.py": {"set", "clear"},
    "engine/allowlist.py": {"apply_upload", "revert_to_env"},
    "engine/branding.py": {"set_logo", "remove_logo", "set_name", "remove_name"},
    "engine/plan_location.py": {"set_location", "clear_location", "probe_location",  # v0.24 (probe: read-only)
                                "set_source", "set_poll_seconds", "probe_sharepoint"},  # v0.26
    "engine/plan_writeback.py": {"set_writeback"},  # v0.26
    "engine/ms_connection.py": {"set_setting", "clear_setting", "set_secret", "clear_secret",
                                "check_connection"},  # v0.26 (check: read-only)
}


def test_every_admin_writer_calls_require_admin_first():
    """Server-side check: the first statement of every Admin write function is require_admin(...)."""
    for rel, names in ADMIN_WRITERS.items():
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        found = set()
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names
                   and not any(getattr(d, "id", None) == "abstractmethod" for d in n.decorator_list)):
            body = [st for st in fn.body if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant))]
            first = body[0]
            assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call), (rel, fn.name)
            assert getattr(first.value.func, "id", None) == "require_admin", (rel, fn.name)
            found.add(fn.name)
        assert found == names, rel
