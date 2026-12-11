"""SecretStore: client secrets (later: SharePoint / Graph credentials), never stored in plain text.

v0.23 (Client Configurability 1a) built the store; v0.26 (1c) registers its first name, the Microsoft
Graph client secret (MS_CLIENT_SECRET). Names are fixed in code: there is no register function and no
constructor argument for them (tests may still monkeypatch SECRET_NAMES).

Local implementation DbSecretStore: Fernet (cryptography; AES-128-CBC + HMAC-SHA256, authenticated)
with the key in SECRETS_ENCRYPTION_KEY. Fail closed: no key or a bad key -> SecretStoreUnavailable, and
nothing is read or written. The plaintext carries its own name and is checked on decryption, so a
ciphertext copied to another name does not decrypt. Values never appear in audit events (only
{"set": true/false}), logs, the UI (status only: set / not set / when / by whom) or error messages.
Later: an Azure Key Vault implementation behind the same interface (make_secret_store()).
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import ClientSecret, record_event, utcnow_naive
from cutover.engine.admin_access import AdminActor, require_admin

# The ONLY secret names the store accepts. Empty in 1a; v0.26 (1c): the Microsoft Graph client secret,
# shared by the SharePoint plan source and (1e) Graph mail.
MS_CLIENT_SECRET = "ms.client_secret"
SECRET_NAMES: frozenset[str] = frozenset({MS_CLIENT_SECRET})
MAX_SECRET_CHARS = 4096
KEY_VAR = "SECRETS_ENCRYPTION_KEY"


class SecretStoreUnavailable(RuntimeError):
    """The store is locked (no or bad key, value stored under another key). Message is safe to show."""


class SecretNameError(ValueError):
    """Not a registered secret name."""


@dataclass(frozen=True)
class SecretStatus:
    name: str
    is_set: bool
    updated_utc: datetime | None = None
    updated_by: str | None = None


class SecretStore(ABC):
    @abstractmethod
    def available(self) -> tuple[bool, str]:
        """(usable, reason) - reason is safe to show."""

    @abstractmethod
    def status(self, name: str) -> SecretStatus: ...

    @abstractmethod
    def set(self, admin: AdminActor, name: str, value: str) -> None: ...

    @abstractmethod
    def clear(self, admin: AdminActor, name: str) -> bool: ...

    @abstractmethod
    def get(self, name: str) -> str | None:
        """INTERNAL use by adapters only (never UI, chat, logs). None = not set."""


def _check_name(name: str) -> str:
    if name not in SECRET_NAMES:
        raise SecretNameError("unknown secret name")
    return name


class DbSecretStore(SecretStore):
    def __init__(self, engine: Engine, settings: Settings) -> None:
        self._engine = engine
        self._settings = settings

    def _fernet(self) -> tuple[Fernet, str]:
        raw = self._settings.secrets_encryption_key.get_secret_value().strip()
        if not raw:
            raise SecretStoreUnavailable(f"secret store locked: {KEY_VAR} is not set")
        try:
            f = Fernet(raw.encode())
        except (ValueError, TypeError):
            raise SecretStoreUnavailable(f"secret store locked: {KEY_VAR} is not a valid key") from None
        return f, hashlib.sha256(raw.encode()).hexdigest()[:16]

    def available(self) -> tuple[bool, str]:
        try:
            self._fernet()
        except SecretStoreUnavailable as exc:
            return False, str(exc)
        return True, "secret store ready"

    def status(self, name: str) -> SecretStatus:
        _check_name(name)
        with Session(self._engine) as s:
            row = s.get(ClientSecret, name)
            if row is None:
                return SecretStatus(name, False)
            return SecretStatus(name, True, row.updated_utc, row.updated_by)

    def set(self, admin: AdminActor, name: str, value: str) -> None:
        require_admin(admin, self._settings)
        _check_name(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("the secret is empty")
        if len(value) > MAX_SECRET_CHARS:
            raise ValueError(f"the secret is longer than {MAX_SECRET_CHARS} characters")
        f, fp = self._fernet()
        token = f.encrypt(json.dumps({"n": name, "v": value}).encode()).decode()
        now = utcnow_naive()
        with Session(self._engine) as s, s.begin():
            row = s.get(ClientSecret, name)
            was_set = row is not None
            if row is None:
                s.add(ClientSecret(name=name, ciphertext=token, key_fingerprint=fp,
                                   updated_by=admin.audit_actor, updated_utc=now))
            else:
                row.ciphertext, row.key_fingerprint = token, fp
                row.updated_by, row.updated_utc = admin.audit_actor, now
            record_event(s, actor=admin.audit_actor, event_type="secret_set", sim_utc=now, entity_type="secret",
                         entity_id=name, before={"set": was_set}, after={"set": True},
                         reason="secret changed in the Admin tab (value never recorded)")

    def clear(self, admin: AdminActor, name: str) -> bool:
        require_admin(admin, self._settings)
        _check_name(name)
        now = utcnow_naive()
        with Session(self._engine) as s, s.begin():
            row = s.get(ClientSecret, name)
            if row is None:
                return False
            s.delete(row)
            record_event(s, actor=admin.audit_actor, event_type="secret_cleared", sim_utc=now,
                         entity_type="secret", entity_id=name, before={"set": True}, after={"set": False},
                         reason="secret removed in the Admin tab")
        return True

    def get(self, name: str) -> str | None:
        _check_name(name)
        f, fp = self._fernet()
        with Session(self._engine) as s:
            row = s.get(ClientSecret, name)
            if row is None:
                return None
            token, stored_fp = row.ciphertext, row.key_fingerprint
        if stored_fp != fp:
            raise SecretStoreUnavailable("secret stored with a different key; set it again")
        try:
            data = json.loads(f.decrypt(token.encode()).decode())
        except (InvalidToken, ValueError):
            raise SecretStoreUnavailable("secret cannot be decrypted; set it again") from None
        if not isinstance(data, dict) or data.get("n") != name or not isinstance(data.get("v"), str):
            raise SecretStoreUnavailable("secret cannot be decrypted; set it again")
        return data["v"]


def make_secret_store(engine: Engine, settings: Settings) -> SecretStore:
    """The configured store. Azure later: a Key Vault implementation selected here."""
    return DbSecretStore(engine, settings)
