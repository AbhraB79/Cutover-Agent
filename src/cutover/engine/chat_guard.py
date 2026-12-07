"""Precision guard for chat answers (golden rule 1: code decides facts, the LLM only phrases).

Every number, task ID, task name and email address in a final answer must appear in THIS
question's tool results (or in the question itself). Anything else is a fabricated or stale
fact: the chat loop asks the model once to correct it, and if the second answer still fails,
the viewer gets a "could not verify" message. The unverified text is never shown, logged
or stored, and neither are the offending values.

Checks (pure, deterministic):
- numbers: every digit token (12, 4.5, 16:00, 2026-12-05) must equal a token in the evidence;
  number WORDS (three, twenty-five) are converted and checked the same way;
- task IDs: any known task ID in the text (case-sensitive, whole token) must have been
  returned by a tool this question (hidden IDs never are);
- task names: any known task name of >= 8 characters or with a space (case-sensitive) must
  occur in the evidence (shorter names are too likely to be ordinary words);
- email addresses: must occur in the evidence.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

# digits right after letters ("tester1", "S4") are part of a word, not a figure: they neither prove
# nor need proof (a task ID is checked as an ID). "10am" / "5min" ARE checked (10, 5).
NUM_RE = re.compile(r"(?<![A-Za-z0-9])\d+(?:[.:/\-]\d+)*")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
          "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
         "ninety": 90}
_WORD_RE = re.compile(r"\b(?:(" + "|".join(_TENS) + r")(?:[- ](" + "|".join(k for k in _UNITS if _UNITS[k] < 10)
                      + r"))?|(" + "|".join(_UNITS) + r")|(hundred|dozen))\b", re.IGNORECASE)
# "one" used as a pronoun, not a quantity
_NOT_A_NUMBER = re.compile(r"\b(?:no|any|every|some|the|this|that|which|each)\s+one\b|\bone\s+another\b",
                           re.IGNORECASE)


def norm_number(token: str) -> str:
    """'40.0' -> '40', '4.50' -> '4.5'; everything else unchanged."""
    if re.fullmatch(r"\d+\.\d+", token):
        token = token.rstrip("0").rstrip(".")
    return token


def _scalars(data: object) -> Iterable[str]:
    if isinstance(data, dict):
        for v in data.values():
            yield from _scalars(v)
    elif isinstance(data, list | tuple | set):
        for v in data:
            yield from _scalars(v)
    elif data is not None and not isinstance(data, bool):
        yield str(data)


@dataclass
class Evidence:
    """Everything the model was shown this question, as plain values."""

    values: list[str] = field(default_factory=list)
    numbers: set[str] = field(default_factory=set)

    def add(self, data: object) -> None:
        for v in _scalars(data):
            self.values.append(v)
            self.numbers.update(norm_number(t) for t in NUM_RE.findall(v))

    @property
    def blob(self) -> str:
        return "\n".join(self.values)


def number_words(text: str) -> list[tuple[str, str]]:
    """(word as written, its digits) for every number word that is used as a quantity."""
    cleaned = _NOT_A_NUMBER.sub(" ", text)
    out = []
    for m in _WORD_RE.finditer(cleaned):
        tens, unit, single, special = m.group(1), m.group(2), m.group(3), m.group(4)
        if tens:
            value = _TENS[tens.lower()] + (_UNITS[unit.lower()] if unit else 0)
        elif single:
            value = _UNITS[single.lower()]
        else:
            value = 100 if special.lower() == "hundred" else 12
        out.append((m.group(0), str(value)))
    return out


def _id_pattern(tid: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(tid)}(?![A-Za-z0-9._-])")


def check(answer: str, ev: Evidence, *, known_ids: Iterable[str], returned_ids: set[str],
          known_names: Iterable[str]) -> list[str]:
    """Problems found (empty = verified). Each entry names the kind and the value, for the
    model's correction round ONLY: never shown to the viewer, logged or stored."""
    problems: list[str] = []
    for tok in NUM_RE.findall(answer):
        if norm_number(tok) not in ev.numbers:
            problems.append(f"number {tok}")
    for word, digits in number_words(answer):
        if digits not in ev.numbers:
            problems.append(f"number '{word}' ({digits})")
    for tid in sorted(set(known_ids), key=len, reverse=True):
        if tid not in returned_ids and _id_pattern(tid).search(answer):
            problems.append(f"task ID {tid}")
    blob = ev.blob
    for name in sorted({n for n in known_names if n and (len(n) >= 8 or " " in n.strip())}, key=len, reverse=True):
        if name in answer and name not in blob:
            problems.append(f"task name '{name}'")
    lower_blob = blob.lower()
    for email in EMAIL_RE.findall(answer):
        if email.lower() not in lower_blob:
            problems.append(f"email {email}")
    return list(dict.fromkeys(problems))
