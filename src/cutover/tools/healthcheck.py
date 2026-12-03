"""Container health checks (Phase 9, M5): `python -m cutover.tools.healthcheck agent|ui`.

agent: healthy when the latest heartbeat is younger than 3 x POLL_INTERVAL_SECONDS (REAL
       time). A standby instance (another agent holds the lease) writes no heartbeat and
       reports unhealthy on purpose: it is not doing the work.
ui:    healthy when Streamlit's own health endpoint answers "ok".
Exit code 0 = healthy, 1 = unhealthy. Prints one short line, never configuration values.
"""

from __future__ import annotations

import sys
import urllib.request

from sqlalchemy.orm import Session

from cutover.config import get_settings
from cutover.db import latest_heartbeat, make_engine, utcnow_naive


def check_agent() -> tuple[bool, str]:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        with Session(engine) as s:
            hb = latest_heartbeat(s)
    finally:
        engine.dispose()
    if hb is None:
        return False, "no heartbeat yet"
    age = (utcnow_naive() - hb.real_utc).total_seconds()
    limit = 3 * settings.poll_interval_seconds
    return age <= limit, f"last heartbeat {age:.0f}s ago (limit {limit}s)"


def check_ui(url: str = "http://127.0.0.1:8501/_stcore/health") -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - fixed local URL
            body = resp.read(20).decode(errors="replace").strip()
        return body == "ok", f"streamlit health: {body}"
    except OSError as exc:
        return False, f"streamlit health: {type(exc).__name__}"


def main(argv: list[str]) -> int:
    which = argv[1] if len(argv) > 1 else "agent"
    ok, msg = check_ui() if which == "ui" else check_agent()
    print(("healthy: " if ok else "UNHEALTHY: ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
