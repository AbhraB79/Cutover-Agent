"""Run Alembic migrations from code (both containers call this at startup via init_db).

WHY programmatic: the agent and UI must work on a fresh volume and on an existing
/data/cutover.db without anyone typing `alembic upgrade`. The baseline revision
only creates tables that are missing, so a database made by create_all() in
Phases 0-3 upgrades in place without stamping.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine
from sqlalchemy.exc import DBAPIError

SCRIPT_DIR = Path(__file__).resolve().parent / "migrations"
log = logging.getLogger("cutover.migrate")


def alembic_config(connection: Connection | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPT_DIR))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def upgrade_to_head(engine: Engine, attempts: int = 5) -> None:
    """Upgrade, retrying briefly: agent and UI may start at the same moment and race
    on the same SQLite file ('table already exists' / 'database is locked')."""
    for attempt in range(1, attempts + 1):
        try:
            with engine.begin() as conn:
                command.upgrade(alembic_config(conn), "head")
            return
        except DBAPIError:
            if attempt == attempts:
                raise
            log.warning("migration retry", extra={"fields": {"event": "migration_retry", "attempt": attempt}})
            time.sleep(0.5 * attempt)
