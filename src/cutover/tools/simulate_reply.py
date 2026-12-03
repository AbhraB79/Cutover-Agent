"""Put a reply into the mock mailbox as if an assignee had answered.

    python -m cutover.tools.simulate_reply TS-PM-001 tester1@example.com 'DONE'

Only works with MAIL_PROVIDER=mock (it writes to the database mailbox, which a
real provider never reads). Exit code 0 = stored, 2 = refused / bad input.
"""

from __future__ import annotations

import argparse
import sys

from cutover.adapters.mail_mock import simulate_reply
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import init_db, make_engine


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Simulate an email reply (mock mailbox only)")
    ap.add_argument("task_id")
    ap.add_argument("from_email")
    ap.add_argument("text")
    args = ap.parse_args(argv)

    settings = get_settings()
    if settings.mail_provider != "mock":
        print(f"refused: MAIL_PROVIDER is '{settings.mail_provider}', simulate_reply needs 'mock'", file=sys.stderr)
        return 2
    engine = make_engine(settings.database_url)
    try:
        init_db(engine)
        msg = simulate_reply(engine, SimulatedClock(engine, settings.tz), args.task_id, args.from_email, args.text)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    print(f"Inbound reply stored: id={msg.id} task={msg.task_id} from={msg.from_addr} subject={msg.subject!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
