"""CLI: import (or just validate) the cutover plan.

    python -m cutover.agent.import_plan              # import the plan in force (Admin file, else PLAN_PATH)
    python -m cutover.agent.import_plan --validate   # rules only, DB untouched
    python -m cutover.agent.import_plan --path other.xlsx --strict

Exit code 0 = imported/valid, 1 = import failed (fatal error or IMPORT_STRICT).
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter

from cutover.adapters.plan_excel import make_plan_source
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import init_db, make_engine
from cutover.engine.plan_location import SHAREPOINT_REFUSAL, is_sharepoint
from cutover.engine.runtime_config import resolve_offline
from cutover.engine.plan_import import ImportReport
from cutover.engine.plan_store import run_import, validate_plan


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import the cutover plan (FR-01)")
    ap.add_argument("--path", help="plan file (default: the plan in force: the Production Cutover page choice, "
                                   "else PLAN_PATH)")
    ap.add_argument("--validate", action="store_true", help="validate only; do not write the DB")
    ap.add_argument("--strict", action="store_true", help="force IMPORT_STRICT=true for this run")
    args = ap.parse_args(argv)

    settings = get_settings() if args.path else resolve_offline(get_settings())  # v0.24: the file in force
    if not args.path and is_sharepoint(settings):  # v0.26: the agent imports a SharePoint plan
        print(f"REFUSED: {SHAREPOINT_REFUSAL} The agent imports it; use Production Cutover -> Plan source -> Test source.")
        return 2
    if args.strict:
        settings = settings.model_copy(update={"import_strict": True})
    source = make_plan_source(settings, args.path)

    if args.validate:
        report = validate_plan(source, settings)
    else:
        engine = make_engine(settings.database_url)
        init_db(engine)
        report = run_import(engine, source, settings, SimulatedClock(engine, settings.tz), actor="cli")
        engine.dispose()
    print(format_report(report, verb="validated" if args.validate else "imported"))
    return 0 if report.ok else 1


def format_report(report: ImportReport, verb: str) -> str:
    lines = [f"Plan {report.source}: {'OK, ' + verb if report.ok else 'FAILED'} (strict={report.strict})"]
    if report.fatal:
        lines.append(f"  FATAL: {report.fatal}")
    lines.append("  " + ", ".join(f"{k}={v}" for k, v in report.counts.items()))
    for e in report.errors:
        where = f"row {e.sheet_row}" + (f" (Row # {e.row_no})" if e.row_no is not None else "") if e.sheet_row else ""
        lines.append(f"  ERROR {e.code} {where}: {e.message}")
    for code, n in sorted(Counter(w.code for w in report.warnings).items()):
        lines.append(f"  warning {code}: {n}")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
