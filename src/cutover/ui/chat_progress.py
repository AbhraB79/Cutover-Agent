"""Chat page progress (Phase 17): live status lines and the reveal of an ALREADY VERIFIED answer.

Status lines: engine.chat.answer_question(on_step=...) passes step keys chosen by code (STEP_START,
one of our own tool names, STEP_OTHER, STEP_VERIFY). STEP_LABELS turns them into fixed friendly
text; nothing the model wrote is ever shown as a status.

Reveal (perceived streaming, option A): the page receives the answer only after the precision
guard (engine.chat_guard) passed, so the text is final. reveal_chunks() splits the escaped text
ONLY at whitespace: every prefix on screen consists of whole tokens of the verified text, so a
number ("120" never shows as "12"), a task ID or an escape sequence is never cut. The joined chunks
equal the text exactly. A long answer reveals in at most REVEAL_BUDGET_S seconds.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator

from cutover.engine.chat import STEP_OTHER, STEP_START, STEP_VERIFY

STEP_LABELS: dict[str, str | None] = {
    STEP_START: "Reading your question...",
    STEP_VERIFY: "Checking the numbers...",
    STEP_OTHER: "Working on it...",
    "final_answer": None,  # the guard step ("Checking the numbers...") follows at once
    "my_scope": "Checking what you can see...",
    "list_tasks": "Listing tasks...",
    "ready_for_execution": "Looking up tasks ready to start...",
    "get_task": "Reading the task details...",
    "overdue_tasks": "Looking up overdue tasks...",
    "progress_summary": "Counting tasks by status...",
    "what_is_blocking": "Checking what is blocking...",
    "schedule_forecast": "Checking the schedule forecast...",
    "cutover_schedule": "Reading the cutover schedule...",
    "schedule_timeline": "Reading the phase and stream dates...",
    "explain_terms": "Looking up the definition...",
    "overdue_by": "Grouping overdue tasks...",
    "find_tasks": "Searching tasks...",
    "page_list": "Fetching the next page...",
    "completion_curve": "Reading the completion curve...",
    "make_chart": "Building the chart...",
    "show_table": "Preparing the table...",
    "cutover_brief": "Preparing the status brief...",
    "delay_what_if": "Running the delay what-if...",
}
FALLBACK_LABEL = STEP_LABELS[STEP_OTHER]
MAX_CHUNKS = 60
CHUNK_DELAY_S = 0.02
REVEAL_BUDGET_S = 1.5  # a long answer reveals in at most this long (fast: no slow typing effect)
_TOKEN = re.compile(r"\s+|\S+\s*")


def step_label(key: str) -> str | None:
    """Fixed label for a step key; None = no status line. Unknown keys get the generic label."""
    return STEP_LABELS[key] if key in STEP_LABELS else FALLBACK_LABEL


def reveal_chunks(text: str, max_chunks: int = MAX_CHUNKS) -> list[str]:
    """Split at whitespace only (whole tokens, trailing whitespace kept), at most max_chunks pieces.
    ''.join(result) == text, always."""
    tokens = _TOKEN.findall(text)
    if not tokens:
        return []
    per = -(-len(tokens) // max_chunks)  # ceil: group words so long answers stay within the budget
    return ["".join(tokens[i:i + per]) for i in range(0, len(tokens), per)]


def chunk_delay(n_chunks: int) -> float:
    return min(CHUNK_DELAY_S, REVEAL_BUDGET_S / n_chunks) if n_chunks else 0.0


def reveal(text: str, sleep: Callable[[float], None] = time.sleep) -> Iterator[str]:
    """Generator for st.write_stream: yields the verified text in whole-token chunks."""
    chunks = reveal_chunks(text)
    delay = chunk_delay(len(chunks))
    for i, chunk in enumerate(chunks):
        if i:
            sleep(delay)
        yield chunk


class StatusLines:
    """Collects the fixed labels of the steps so far (consecutive repeats collapsed), for st.status."""

    def __init__(self, show: Callable[[list[str]], None]) -> None:
        self.lines: list[str] = []
        self._show = show

    def __call__(self, key: str) -> None:
        label = step_label(key)
        if label is None or (self.lines and self.lines[-1] == label and label != STEP_LABELS[STEP_VERIFY]):
            return
        self.lines.append(label)
        self._show(self.lines)
