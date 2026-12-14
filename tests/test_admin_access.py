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


# v0.27 separation of duties: two lists. A writer belongs to exactly one side; its FIRST statement is that
# side's require_* call. The plan-source writers moved from ADMIN_WRITERS to CM_WRITERS on purpose (v0.27).
ADMIN_WRITERS = {
    "engine/client_settings.py": {"set_value", "clear_value"},  # Admin keys only (owner check inside)
    "adapters/secret_store.py": {"set", "clear"},
    "engine/allowlist.py": {"apply_upload", "revert_to_env"},
    "engine/branding.py": {"set_logo", "remove_logo", "set_name", "remove_name"},
    "engine/ms_connection.py": {"set_setting", "clear_setting", "set_secret", "clear_secret",
                                "check_connection"},  # v0.26 (check: read-only)
}
CM_WRITERS = {
    "engine/client_settings.py": {"set_plan_value", "clear_plan_value"},  # v0.27: plan keys only
    "engine/plan_location.py": {"set_location", "clear_location", "probe_location",  # v0.24 (probe: read-only)
                                "set_source", "set_poll_seconds", "probe_sharepoint"},  # v0.26
    "engine/plan_writeback.py": {"set_writeback", "acknowledge_external_change"},  # v0.26; ack checked since v0.27
    "engine/schedule_shift.py": {"preview_schedule_shift", "request_schedule_shift",  # v0.28 (preview: read-only)
                                 "resolve_alarm"},
}
GUARD = {"require_admin": ADMIN_WRITERS, "require_cutover_manager": CM_WRITERS}
ACTOR_TYPES = {"AdminActor": "require_admin", "CutoverManagerActor": "require_cutover_manager"}


def _functions(rel: str):
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
            and not any(getattr(d, "id", None) == "abstractmethod" for d in n.decorator_list)]


def _first_call(fn: ast.FunctionDef) -> str | None:
    body = [st for st in fn.body if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant))]
    first = body[0]
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Call):
        return getattr(first.value.func, "id", None)
    return None


@pytest.mark.parametrize("guard", sorted(GUARD))
def test_every_writer_calls_its_require_first(guard):
    """Server-side check: the first statement of every listed writer is its side's require_*(...)."""
    for rel, names in GUARD[guard].items():
        found = set()
        for fn in (f for f in _functions(rel) if f.name in names):
            assert _first_call(fn) == guard, (rel, fn.name)
            found.add(fn.name)
        assert found == names, rel


def test_the_two_lists_never_share_a_writer():
    for rel in set(ADMIN_WRITERS) & set(CM_WRITERS):
        assert not (ADMIN_WRITERS[rel] & CM_WRITERS[rel]), rel


def test_every_public_function_taking_an_actor_is_listed_on_its_side():
    """A new writer cannot slip in unlisted: a public function with an AdminActor / CutoverManagerActor
    parameter in any engine or adapter module must be in the list of that actor's side."""
    for path in sorted((SRC / "engine").glob("*.py")) + sorted((SRC / "adapters").glob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in ("engine/admin_access.py", "engine/cm_access.py"):
            continue
        for fn in _functions(rel):
            if fn.name.startswith("_"):
                continue
            kinds = {getattr(a.annotation, "id", None) for a in fn.args.args + fn.args.kwonlyargs} & set(ACTOR_TYPES)
            for kind in kinds:
                assert fn.name in GUARD[ACTOR_TYPES[kind]].get(rel, set()), (rel, fn.name, kind)
