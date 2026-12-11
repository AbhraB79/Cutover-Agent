"""Shared pytest fixtures.

TEST ISOLATION FROM .env: docker compose injects .env into the containers (env_file), and
Settings (pydantic BaseSettings) reads the process environment for every field a test does
not pass explicitly. Tests must never see the developer's real values (TIMEZONE, follow-up
timers, DATABASE_URL, API key, mail password ...): the suite is written for the safe
defaults. So pytest_configure removes every environment variable named after a Settings
field (any letter case: Settings is case-insensitive) BEFORE any test module is imported.
Tests that need a value set it with monkeypatch.setenv. The same suite therefore passes
under `docker run` and `docker compose run`.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import MutableMapping
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from cutover.config import Settings, get_settings
from plan_helpers import SAMPLE_PLAN

SETTINGS_ENV = frozenset(name.upper() for name in Settings.model_fields)
REAL_DATA_DIR = "/data/"  # where the real database lives in the containers


def strip_settings_env(environ: MutableMapping[str, str] = os.environ) -> list[str]:
    """Remove every Settings variable from environ. Returns the NAMES removed (never values)."""
    removed = [key for key in list(environ) if key.upper() in SETTINGS_ENV]
    for key in removed:
        del environ[key]
    return sorted(removed)


def pytest_configure(config: pytest.Config) -> None:
    strip_settings_env()
    get_settings.cache_clear()


def _is_real_database(url: object) -> bool:
    try:
        database = make_url(str(url)).database or ""
    except Exception:  # noqa: BLE001 - not a URL we can read: let SQLAlchemy complain
        return False
    return database.startswith(REAL_DATA_DIR)


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch):
    """Fail any test that opens a database under /data. Example: get_settings() without a
    monkeypatched DATABASE_URL falls back to the default sqlite:////data/cutover.db.
    Both cutover.db.make_engine and make_readonly_engine build engines through this name."""
    import cutover.db as db

    real = db.create_engine

    def guarded(url, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if _is_real_database(url):
            raise AssertionError("test tried to open the real database under /data; "
                                 "monkeypatch DATABASE_URL to a tmp_path database")
        return real(url, *args, **kwargs)

    monkeypatch.setattr(db, "create_engine", guarded)


@pytest.fixture
def sample_copy(tmp_path) -> Path:
    """A writable copy of the sample plan. The original is never modified."""
    dst = tmp_path / "plan.xlsx"
    shutil.copyfile(SAMPLE_PLAN, dst)
    return dst


ADMIN_PW = "test-admin-password"


@pytest.fixture(autouse=True)
def _ui_admin_password(monkeypatch):
    """Phase 9: UI write actions need UI_ADMIN_PASSWORD; every test runs with a known one."""
    monkeypatch.setenv("UI_ADMIN_PASSWORD", ADMIN_PW)


@pytest.fixture
def no_network(monkeypatch):
    """v0.26: any attempt to open a socket fails the test (Graph tests run on scripted transports only)."""
    import socket

    def refuse(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
