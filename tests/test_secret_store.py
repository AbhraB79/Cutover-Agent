"""v0.23 secret store: encrypted at rest, fail closed, write-only, never in events/logs/masked output."""

import ast
import logging
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from cutover.adapters import secret_store as ss
from cutover.config import Settings
from cutover.db import ClientSecret, Event, init_db, make_engine
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token

SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"
PW = "admin-pw"
NAME = "test.only.secret"
VALUE = "S3cret-Value-For-Tests-Only"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "SECRET_NAMES", frozenset({NAME, "test.other"}))  # test-only names
    engine = make_engine(f"sqlite:///{tmp_path / 's.db'}")
    init_db(engine)
    key = Fernet.generate_key().decode()
    settings = Settings(admin_password=SecretStr(PW), secrets_encryption_key=SecretStr(key))
    yield engine, settings, AdminActor(token=admin_token(PW))
    engine.dispose()


def test_only_the_microsoft_client_secret_is_registered():
    """1a: none; v0.26 (1c): the Microsoft Graph client secret, shared with 1e Graph mail."""
    assert ss.SECRET_NAMES == frozenset({ss.MS_CLIENT_SECRET}) == frozenset({"ms.client_secret"})


def test_names_cannot_be_registered_outside_tests():
    """No src code assigns or extends SECRET_NAMES except its one definition, and the store takes no
    name list from its caller."""
    defs = 0
    for path in SRC.rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(src)):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for t in targets:
                name = t.id if isinstance(t, ast.Name) else getattr(t, "attr", None)
                if name == "SECRET_NAMES":
                    assert path.name == "secret_store.py", path
                    defs += 1
    assert defs == 1
    import inspect
    assert list(inspect.signature(ss.DbSecretStore.__init__).parameters) == ["self", "engine", "settings"]


def test_roundtrip_is_encrypted_at_rest_and_audited_without_the_value(env, caplog):
    engine, settings, admin = env
    store = ss.make_secret_store(engine, settings)
    assert store.status(NAME).is_set is False
    with caplog.at_level(logging.DEBUG):
        store.set(admin, NAME, VALUE)
    assert store.get(NAME) == VALUE
    st = store.status(NAME)
    assert st.is_set and st.updated_by == "ui:Admin" and st.updated_utc is not None
    with engine.connect() as c:
        dump = "\n".join(str(r) for t in ("client_secrets", "events", "client_settings")
                         for r in c.execute(text(f"SELECT * FROM {t}")).all())
    assert VALUE not in dump and VALUE not in caplog.text
    assert VALUE not in repr(st)
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "secret_set")).one()
    assert ev.after_json == '{"set": true}' and ev.entity_id == NAME
    assert store.clear(admin, NAME) is True and store.status(NAME).is_set is False
    assert store.get(NAME) is None and store.clear(admin, NAME) is False


@pytest.mark.parametrize("key", ["", "not-a-fernet-key"])
def test_missing_or_bad_key_fails_closed(env, key):
    engine, settings, admin = env
    locked = ss.make_secret_store(engine, settings.model_copy(update={"secrets_encryption_key": SecretStr(key)}))
    ok, reason = locked.available()
    assert not ok and ss.KEY_VAR in reason and (not key or key not in reason)
    with pytest.raises(ss.SecretStoreUnavailable):
        locked.set(admin, NAME, VALUE)
    with Session(engine) as s:
        assert s.scalars(select(ClientSecret)).all() == []


def test_value_under_another_key_does_not_decrypt(env):
    engine, settings, admin = env
    ss.make_secret_store(engine, settings).set(admin, NAME, VALUE)
    other = settings.model_copy(update={"secrets_encryption_key": SecretStr(Fernet.generate_key().decode())})
    with pytest.raises(ss.SecretStoreUnavailable) as exc:
        ss.make_secret_store(engine, other).get(NAME)
    assert VALUE not in str(exc.value)


def test_ciphertext_moved_to_another_name_does_not_decrypt(env):
    engine, settings, admin = env
    store = ss.make_secret_store(engine, settings)
    store.set(admin, NAME, VALUE)
    store.set(admin, "test.other", "other")
    with Session(engine) as s, s.begin():
        a, b = s.get(ClientSecret, NAME), s.get(ClientSecret, "test.other")
        b.ciphertext = a.ciphertext
    with pytest.raises(ss.SecretStoreUnavailable):
        store.get("test.other")


def test_unknown_names_and_non_admins_are_refused(env):
    engine, settings, admin = env
    store = ss.make_secret_store(engine, settings)
    with pytest.raises(ss.SecretNameError):
        store.set(admin, "anthropic_api_key", VALUE)
    with pytest.raises(ss.SecretNameError):
        store.get("not.registered")
    for bad in (None, AdminActor(token="forged")):
        with pytest.raises(AdminAccessError):
            store.set(bad, NAME, VALUE)
        with pytest.raises(AdminAccessError):
            store.clear(bad, NAME)
    with pytest.raises(ValueError):
        store.set(admin, NAME, "   ")


def test_new_secret_settings_are_masked():
    s = Settings(admin_password=SecretStr("pw-xyz"), secrets_encryption_key=SecretStr("k-xyz"))
    shown = s.masked_dict()
    assert shown["ADMIN_PASSWORD"] == "****" and shown["SECRETS_ENCRYPTION_KEY"] == "****"
    assert "pw-xyz" not in str(shown) and "k-xyz" not in str(shown)
    assert Settings().masked_dict()["SECRETS_ENCRYPTION_KEY"] == "(not set)"


def test_agent_redacts_the_new_secrets_in_logs():
    src = (SRC / "agent" / "main.py").read_text(encoding="utf-8")
    call = src[src.index("setup_logging(secrets="):]
    call = call[: call.index("))") + 2]
    for field in ("admin_password", "secrets_encryption_key", "ui_admin_password"):
        assert f"settings.{field}.get_secret_value()" in call
