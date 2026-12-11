"""THE run-time Settings resolver (v0.24): .env Settings + what the Admin configured in the database.

resolve_settings() composes, in this order:
- the effective allow-list (engine/allowlist.apply_allowlist; v0.23),
- the plan file in force (engine/plan_location.with_plan_path; v0.24).
With nothing configured in the Admin tab it returns the SAME object it was given, so behaviour is exactly
as before (tests/test_runtime_config.py). engine/allowlist.resolve_settings is a thin alias kept for the
existing callers (agent tick, ui/common.runtime_settings, CLIs).

fail_closed() is what a caller uses when the database cannot be read: an empty allow-list (nothing sent,
no reply processed) and an unresolvable plan path (nothing imported or written back), never the possibly
wider .env list or a possibly different .env plan file.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.engine.allowlist import apply_allowlist
from cutover.engine.plan_location import unresolved_path, with_plan_path


def resolve_settings(s: Session, base: Settings) -> Settings:
    return with_plan_path(s, apply_allowlist(s, base))


def fail_closed(base: Settings) -> Settings:
    return base.model_copy(update={"allowlist_emails": [], "plan_path": unresolved_path(base)})


def resolve_offline(base: Settings) -> Settings:
    """For the CLIs (import_plan, reset_test_state): resolve through a READ-ONLY connection, so a CLI uses
    the same plan file as the agent and the UI. No database file yet = nothing configured = base. Any other
    failure is raised: a CLI must not quietly fall back to a possibly different .env plan file."""
    from pathlib import Path

    from sqlalchemy.engine import make_url

    from cutover.db import make_readonly_engine

    url = make_url(base.database_url)
    if url.get_backend_name() == "sqlite" and (not url.database or url.database == ":memory:"
                                               or not Path(url.database).exists()):
        return base
    engine = make_readonly_engine(base.database_url)
    try:
        with Session(engine) as s:
            return resolve_settings(s, base)
    finally:
        engine.dispose()
