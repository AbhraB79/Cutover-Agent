"""Role-based access (golden rule 7): enforced in code by engine.access."""

import pytest
from sqlalchemy.orm import Session

from chat_helpers import T1, T2, T3, build
from cutover.db import Task
from cutover.engine.access import AccessError, Principal, Role, known_people, known_streams, make_principal, visible_task_ids


@pytest.fixture
def env(tmp_path):
    engine, ro, clock, plan = build(tmp_path)
    yield engine, ro
    engine.dispose()
    ro.dispose()


def vis(engine, **kw):
    with Session(engine) as s:
        return visible_task_ids(s, make_principal(s, **kw))


def test_assignee_sees_primary_and_backup_tasks_only(env):
    engine, _ = env
    assert vis(engine, role="Assignee", email=T1) == {"A", "C"}  # A primary, C backup
    assert vis(engine, role="Assignee", email="TESTER2@example.com ") == {"A", "B"}
    assert vis(engine, role="Assignee", email=T3) == {"C", "D", "E"}


def test_workstream_lead_sees_one_stream(env):
    engine, _ = env
    assert vis(engine, role="Workstream Lead", stream="finance") == {"B", "C", "D"}
    assert vis(engine, role="Workstream Lead", stream="HR") == {"E"}


@pytest.mark.parametrize("role", ["Cutover Manager", "Leadership"])
def test_manager_and_leadership_see_everything(env, role):
    engine, _ = env
    assert vis(engine, role=role) == {"A", "B", "C", "D", "E"}


def test_removed_tasks_are_never_visible(env):
    engine, _ = env
    with Session(engine) as s, s.begin():
        s.get(Task, "E").removed = True
    assert "E" not in vis(engine, role="Leadership")
    assert vis(engine, role="Assignee", email=T3) == {"C", "D"}


@pytest.mark.parametrize("kw", [
    {"role": "Admin"},
    {"role": "Assignee", "email": "stranger@evil.com"},
    {"role": "Assignee", "email": ""},
    {"role": "Workstream Lead", "stream": "Nope"},
    {"role": "Workstream Lead", "stream": None},
])
def test_invalid_viewers_are_refused(env, kw):
    engine, _ = env
    with Session(engine) as s, pytest.raises(AccessError):
        make_principal(s, **kw)


def test_pickers_list_people_and_streams(env):
    engine, _ = env
    with Session(engine) as s:
        assert known_people(s) == [T1, T2, T3]
        assert known_streams(s) == ["Basis", "Finance", "HR"]


def test_principal_labels():
    assert Principal(Role.ASSIGNEE, email=T1).label == f"Assignee {T1}"
    assert Principal(Role.WORKSTREAM_LEAD, stream="Basis").label == "Workstream Lead (Basis)"
    assert Principal(Role.LEADERSHIP).sees_everything and not Principal(Role.ASSIGNEE, email=T1).sees_everything
