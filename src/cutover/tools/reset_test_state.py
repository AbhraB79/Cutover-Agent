"""TEST-ONLY offline fallback: reset the test state while the agent is STOPPED.

    docker compose stop agent
    docker compose run --rm agent python -m cutover.tools.reset_test_state
    docker compose start agent

While the agent runs, use the Test lab page instead: the agent executes the reset itself.

A thin wrapper around engine.test_lab.reset_test, with the SAME safety refusals as the Test lab
and no override: mock mail and chat, DRY_RUN=true, a SQLite file database, the plan file present.
It also refuses while an agent holds the lease (--force runs anyway).
Exit codes: 0 done, 1 failed part-way (the message names the backup), 2 refused.

What a reset does (see reset_test): backups first (--dest, default /data/backups), then a NEW TEST
CYCLE - the previous one is kept as an "Old test" and audit events are never deleted - every task
back to Not Started in the database and the plan Excel (planned dates kept), clock offset 0.
Kept: People, support teams, the imported plan, the IMAP cursor, the agent lease, the pause flag.

Settings come from the environment only (.env is never opened); no mail or chat provider is
created, so nothing is sent and no mailbox is touched.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from sqlalchemy.engine import make_url

from cutover.config import Settings, get_settings
from cutover.db import init_db, make_engine
from cutover.engine.control_requests import Refused
from cutover.engine.runtime_config import resolve_offline
from cutover.engine.test_lab import (  # noqa: F401 - strip_agent_notes is re-exported for callers
    ResetFailed,
    ResetReport,
    reset_refusal,
    reset_test,
    strip_agent_notes,
)

ACTOR = "reset_test_state"
OK, FAILED, REFUSED = 0, 1, 2


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    ap = argparse.ArgumentParser(description="TEST-ONLY: start a new test cycle and reset the plan statuses "
                                             "(offline fallback for the Test lab)")
    ap.add_argument("--force", action="store_true", help="run even though an agent holds the lease")
    ap.add_argument("--dest", default="/data/backups", help="backup directory (default /data/backups)")
    args = ap.parse_args(argv)
    settings = settings or get_settings()
    if make_url(settings.database_url).get_backend_name() == "sqlite":  # others are refused below
        settings = resolve_offline(settings)  # v0.24: reset the plan file in force (Admin file, else PLAN_PATH)

    refused = reset_refusal(settings)  # before any engine: a missing DB file must not be created
    if refused:
        print(f"REFUSED: {refused}")
        return REFUSED
    engine = make_engine(settings.database_url)
    try:
        init_db(engine)  # migrations are already at head normally; never drops anything
        if not args.force:
            from cutover.agent.lease import current_holder

            holder, _, alive = current_holder(engine)
            if alive:
                print(f"REFUSED: an agent is running ({holder}); use the Test lab page, or stop it first "
                      "(docker compose stop agent) or add --force")
                return REFUSED
        try:
            report = reset_test(engine, settings, actor=ACTOR, dest=Path(args.dest))
        except Refused as exc:
            print(f"REFUSED: {exc}")
            return REFUSED
        except ResetFailed as exc:
            print(f"FAILED: {exc}")
            return FAILED
        _print(report)
        return OK
    finally:
        engine.dispose()


def _print(r: ResetReport) -> None:
    print(f"Backups: {r.db_backup}\n         {r.plan_backup}")
    print(f"Started new test cycle {r.new_cycle}; cycle {r.old_cycle} is kept as an old test "
          "(delete it on the Simulated Inbox page when no longer needed)")
    print(f"  tasks       {r.tasks_reset:>6} reset to Not Started (no % complete, actual dates, follow-ups "
          "or agent notes)")
    print("  clock offset       set to 0 (real time); forecast alert state cleared")
    print(f"Plan Excel: {r.plan_rows_reset} task row(s) reset to Not Started, % Complete 0, agent notes removed")
    print("Audit events: none deleted; one 'test_cycle_started' event added")
    if r.paused:
        print("NOTE: the agent is PAUSED (unchanged); resume it in the UI when you are ready")
    print(json.dumps({"result": "reset", **asdict(r)}))


if __name__ == "__main__":
    sys.exit(main())
