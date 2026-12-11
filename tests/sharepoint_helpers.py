"""v0.26 test helpers: a database with a configured Microsoft connection and a SharePoint plan source, served by
one FakeSharePoint (no network)."""

from __future__ import annotations

from dataclasses import dataclass

from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine import ms_connection as mc
from cutover.engine import plan_location as pl
from cutover.engine.admin_access import AdminActor, admin_token
from cutover.engine.cm_access import CutoverManagerActor, cm_token
from cutover.engine.runtime_config import resolve_settings
from graph_fakes import CLIENT, FILE_URL, SECRET, TENANT, FakeSharePoint, sample_bytes

PW = "admin-pw"
CMPW = "cm-pw"  # v0.27: the plan source is written by the Cutover Manager (UI_ADMIN_PASSWORD)


@dataclass
class SpEnv:
    engine: object
    base: Settings
    admin: AdminActor
    fake: FakeSharePoint
    cm: CutoverManagerActor | None = None  # v0.27: plan-source writers (set_source, set_writeback, ...)

    @property
    def settings(self) -> Settings:
        """The resolved runtime settings (plan_path = the SharePoint placeholder)."""
        with Session(self.engine) as s:
            return resolve_settings(s, self.base)

    def events(self, etype: str) -> list[Event]:
        with Session(self.engine) as s:
            return list(s.scalars(select(Event).where(Event.event_type == etype).order_by(Event.id)))

    def tasks(self) -> list[str]:
        with Session(self.engine) as s:
            return sorted(s.scalars(select(Task.task_id).where(Task.removed.is_(False))))


def make_sp_env(tmp_path, monkeypatch, content: bytes | None = None, **settings_kw) -> SpEnv:  # noqa: ANN001
    engine = make_engine(f"sqlite:///{tmp_path / 'sp.db'}")
    init_db(engine)
    base = Settings(admin_password=SecretStr(PW), ui_admin_password=SecretStr(CMPW), secrets_encryption_key=SecretStr(Fernet.generate_key().decode()),
                    plan_path=str(tmp_path / "plan" / "cutover_plan.xlsx"), database_url=f"sqlite:///{tmp_path / 'sp.db'}",
                    **settings_kw)
    admin = AdminActor(token=admin_token(PW))
    cm = CutoverManagerActor(token=cm_token(CMPW))
    fake = FakeSharePoint(content if content is not None else sample_bytes(), modified_by_user="Pat Planner")
    monkeypatch.setattr(mc, "TRANSPORT_FACTORY", lambda: fake)
    with Session(engine) as s, s.begin():
        mc.set_setting(s, admin, base, cs.MS_TENANT_ID, TENANT)
        mc.set_setting(s, admin, base, cs.MS_CLIENT_ID, CLIENT)
        pl.set_source(s, cm, base, "sharepoint", url=FILE_URL)
    mc.set_secret(engine, admin, base, SECRET)
    return SpEnv(engine, base, admin, fake, cm)


__all__ = ["SpEnv", "make_sp_env", "sample_bytes", "FILE_URL"]
