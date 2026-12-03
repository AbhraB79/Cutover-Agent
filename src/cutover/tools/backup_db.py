"""SQLite backup and restore (Phase 9): `python -m cutover.tools.backup_db [...]`.

  backup:   python -m cutover.tools.backup_db                 -> /data/backups/cutover-<UTC>.db
            python -m cutover.tools.backup_db --keep 14 --dest /data/backups
  restore:  python -m cutover.tools.backup_db --restore /data/backups/cutover-<UTC>.db

WHY SQLite's online backup API (not `cp`): the database runs in WAL mode and the agent may
be writing; the API copies a consistent snapshot including the WAL, while the agent keeps
running. Each copy is checked with PRAGMA integrity_check before it counts.

Restore refuses while an agent holds the lease (stop it first: `docker compose stop agent
ui`), unless --force. Standard library only. PostgreSQL later: use pg_dump / Azure PITR
(docs/AZURE_READINESS.md).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from cutover.config import get_settings

PREFIX = "cutover-"


def db_path_from_url(url: str) -> Path:
    u = make_url(url)
    if u.get_backend_name() != "sqlite" or not u.database or u.database == ":memory:":
        raise SystemExit("backup_db works for a SQLite file database only (PostgreSQL: use pg_dump)")
    return Path(u.database)


def _integrity_ok(path: Path) -> bool:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:  # not a database at all
        return False
    finally:
        con.close()


def backup(src: Path, dest_dir: Path, keep: int, now: datetime | None = None, prefix: str = PREFIX) -> Path:
    """Consistent, integrity-checked copy. keep > 0 prunes old `cutover-*` backups (only
    those: a different prefix, e.g. reset_test_state's `reset-`, is never pruned)."""
    if not src.exists():
        raise SystemExit(f"database not found: {src}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    target = dest_dir / f"{prefix}{stamp}.db"
    tmp = target.with_suffix(".tmp")
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    copy = sqlite3.connect(tmp)
    try:
        source.backup(copy)
        # The copy inherits WAL mode: switch it back so a backup is ONE self-contained file
        # (no stray -wal / -shm files left next to it).
        copy.execute("PRAGMA journal_mode=DELETE")
    finally:
        copy.close()
        source.close()
    if not _integrity_ok(tmp):
        tmp.unlink(missing_ok=True)
        raise SystemExit("backup failed the integrity check; nothing kept")
    tmp.replace(target)
    for old in sorted(dest_dir.glob(f"{PREFIX}*.db"))[:-keep] if keep > 0 else []:
        old.unlink()
    return target


def restore(backup_file: Path, db: Path, *, force: bool = False) -> None:
    if not backup_file.exists() or not _integrity_ok(backup_file):
        raise SystemExit(f"not a valid backup: {backup_file}")
    if db.exists() and not force:
        from cutover.agent.lease import current_holder
        from cutover.db import make_engine

        engine = make_engine(f"sqlite:///{db}")
        try:
            holder, _, alive = current_holder(engine)
        finally:
            engine.dispose()
        if alive:
            raise SystemExit(f"an agent is running ({holder}); stop it first (docker compose stop agent ui)")
    src = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
    dst = sqlite3.connect(db)
    try:
        src.backup(dst)  # replaces the content page by page, WAL-safe
    finally:
        dst.close()
        src.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dest", default="/data/backups", help="backup directory (default /data/backups)")
    p.add_argument("--keep", type=int, default=14, help="how many backups to keep (default 14)")
    p.add_argument("--restore", metavar="FILE", help="restore this backup into DATABASE_URL")
    p.add_argument("--force", action="store_true", help="restore even if an agent seems to be running")
    a = p.parse_args(argv)
    db = db_path_from_url(get_settings().database_url)
    if a.restore:
        restore(Path(a.restore), db, force=a.force)
        print(f"restored {Path(a.restore).name} into {db.name}")
    else:
        print(f"backup written: {backup(db, Path(a.dest), a.keep)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
