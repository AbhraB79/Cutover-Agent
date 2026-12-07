"""Role-based access (golden rule 7): who may see which tasks. Enforced in code.

The UI builds a Principal from the session (PoC: role + person/stream picked in the
sidebar; later: the authenticated user). Every query and every chat tool filters
through visible_task_ids(). The LLM never receives or chooses the identity: tool
parameters have no role/email/stream fields, so it cannot widen its own view.

Roles:
- Assignee         tasks where the person is the primary OR backup assignee
- Workstream Lead  tasks of one stream
- Cutover Manager  everything
- Leadership       everything (read-only like every role here)

Auto summary tasks (Phase 12: completed by code from their children) are visible to the
Cutover Manager and Leadership only.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from cutover.db import Person, Task


class Role(StrEnum):
    ASSIGNEE = "Assignee"
    WORKSTREAM_LEAD = "Workstream Lead"
    CUTOVER_MANAGER = "Cutover Manager"
    LEADERSHIP = "Leadership"


class AccessError(ValueError):
    """The requested viewer is not valid (unknown person or stream)."""


@dataclass(frozen=True)
class Principal:
    role: Role
    email: str | None = None  # Assignee
    stream: str | None = None  # Workstream Lead

    @property
    def sees_everything(self) -> bool:
        return self.role in (Role.CUTOVER_MANAGER, Role.LEADERSHIP)

    @property
    def label(self) -> str:
        if self.role == Role.ASSIGNEE:
            return f"Assignee {self.email}"
        if self.role == Role.WORKSTREAM_LEAD:
            return f"Workstream Lead ({self.stream})"
        return str(self.role)


def _norm(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def known_people(s: Session) -> list[str]:
    """Everyone who can be picked as an Assignee: task primaries/backups and the People sheet."""
    emails = set(s.scalars(select(Task.primary_email).where(Task.primary_email.is_not(None), Task.removed.is_(False))))
    emails |= set(s.scalars(select(Task.backup_email).where(Task.backup_email.is_not(None), Task.removed.is_(False))))
    emails |= set(s.scalars(select(Person.email)))
    return sorted({e.strip().lower() for e in emails if e and e.strip()})


def known_streams(s: Session) -> list[str]:
    rows = s.scalars(select(Task.stream).where(Task.stream.is_not(None), Task.removed.is_(False)).distinct())
    return sorted({r.strip() for r in rows if r and r.strip()})


def make_principal(s: Session, role: str, *, email: str | None = None, stream: str | None = None) -> Principal:
    """Validate the viewer chosen in the UI. Unknown role/person/stream -> AccessError."""
    try:
        r = Role(role)
    except ValueError as exc:
        raise AccessError(f"unknown role {role!r}") from exc
    if r == Role.ASSIGNEE:
        e = (email or "").strip().lower()
        if not e or e not in known_people(s):
            raise AccessError("unknown person: pick someone from the plan or the People sheet")
        return Principal(r, email=e)
    if r == Role.WORKSTREAM_LEAD:
        match = next((x for x in known_streams(s) if _norm(x) == _norm(stream)), None)
        if match is None:
            raise AccessError("unknown stream: pick one that exists in the plan")
        return Principal(r, stream=match)
    return Principal(r)


def visible_task_ids(s: Session, p: Principal) -> set[str]:
    """THE access gate. Removed tasks are never visible."""
    q = select(Task.task_id).where(Task.removed.is_(False))
    if p.role == Role.ASSIGNEE:
        e = (p.email or "").lower()
        q = q.where(or_(func.lower(Task.primary_email) == e, func.lower(Task.backup_email) == e))
    elif p.role == Role.WORKSTREAM_LEAD:
        q = q.where(func.lower(func.trim(Task.stream)) == (p.stream or "").strip().lower())
    elif not p.sees_everything:  # pragma: no cover - every Role is handled above
        return set()
    ids = set(s.scalars(q))
    if not p.sees_everything:
        from cutover.engine.summary import auto_summary_ids  # local: summary imports db only, but keep access lean

        ids -= auto_summary_ids(s)
    return ids
