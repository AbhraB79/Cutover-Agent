"""Evaluate the REAL model on the labelled sample replies (run manually; costs tokens).

    python -m cutover.tools.eval_replies [--model claude-sonnet-5-5] [--fixtures PATH]

Prints a confusion table (expected intent x predicted intent), every mismatch
with its confidence and whether the quoted evidence is really in the reply, and
the total token usage. Reads no database and changes nothing. Not part of pytest.

WHY: the handler rules are tested with a fake LLM; this checks the other half,
that the model and our prompt actually produce the intents those tests assume.
Re-run it after any prompt or model change.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from cutover.adapters.llm import AnthropicLLMClient
from cutover.config import get_settings
from cutover.engine.interpreter import INTENTS, evidence_ok

DEFAULT_FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "replies.json"
SHORT = {"COMPLETED": "COMPL", "BLOCKED": "BLOCK", "UNAVAILABLE": "UNAVL", "PROGRESS_UPDATE": "PROGR",
         "QUESTION": "QUEST", "UNCLEAR": "UNCLR", "ERROR": "ERROR"}


def confusion_table(pairs: list[tuple[str, str]]) -> str:
    cols = [*INTENTS, "ERROR"]
    counts = Counter(pairs)
    width = max(len(i) for i in cols) + 2
    lines = ["expected \\ predicted".ljust(width) + "".join(SHORT[c].rjust(7) for c in cols)]
    for exp in INTENTS:
        if not any(e == exp for e, _ in pairs):
            continue
        lines.append(exp.ljust(width) + "".join(str(counts[(exp, c)] or ".").rjust(7) for c in cols))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the labelled replies against the real model")
    ap.add_argument("--model", help="override ANTHROPIC_MODEL")
    ap.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    args = ap.parse_args(argv)

    settings = get_settings()
    if args.model:
        settings = settings.model_copy(update={"anthropic_model": args.model})
    if not settings.anthropic_api_key.get_secret_value():
        print("refused: ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 2
    cases = json.loads(args.fixtures.read_text(encoding="utf-8"))["cases"]
    client = AnthropicLLMClient(settings)

    pairs: list[tuple[str, str]] = []
    mismatches: list[str] = []
    tokens_in = tokens_out = 0
    print(f"Model: {settings.anthropic_model} · {len(cases)} cases · threshold {settings.confidence_threshold}\n")
    for case in cases:
        tag = "[CUT:TS-DEMO-001]" if case["tag"] == "task" else ""
        res = client.classify_reply(task_id="TS-DEMO-001", task_name="Open client 100 for logon",
                                    subject=f"Re: [PoC] {tag} Action required".replace("  ", " "), body=case["body"])
        tokens_in += res.input_tokens or 0
        tokens_out += res.output_tokens or 0
        c = res.classification
        got = c.intent if c else "ERROR"
        pairs.append((case["expected_intent"], got))
        ev = evidence_ok(c.evidence_quote, case["body"]) if c else False
        mark = "ok " if got == case["expected_intent"] else "XX "
        conf = f"{c.confidence:.2f}" if c else "-"
        print(f"{mark}{case['id']:<26} expected {case['expected_intent']:<16} got {got:<16} conf {conf:<5} "
              f"evidence {'ok' if ev else 'MISSING'}")
        if got != case["expected_intent"]:
            mismatches.append(f"- {case['id']}: {res.error or (c.summary if c else '')}")
        elif got == "COMPLETED" and (not ev or c.confidence < settings.confidence_threshold):
            mismatches.append(f"- {case['id']}: right intent, but would go On Hold "
                              f"(confidence {conf}, evidence {'ok' if ev else 'missing'})")

    correct = sum(e == g for e, g in pairs)
    print(f"\nAccuracy: {correct}/{len(pairs)}\n")
    print(confusion_table(pairs))
    unsafe = [e for e, g in pairs if g == "COMPLETED" and e != "COMPLETED"]
    print(f"\nFalse COMPLETED (the dangerous error): {len(unsafe)}")
    if mismatches:
        print("\nNotes:\n" + "\n".join(mismatches))
    print(f"\nTokens: {tokens_in} in / {tokens_out} out")
    return 0 if not unsafe else 1


if __name__ == "__main__":
    sys.exit(main())
