"""Tests for build_plan(): row classification, validation and quarantine.

Uses in-memory RawRow data so each rule is tested in isolation from Excel.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from cutover.adapters.plan_base import PersonRow, PlanData, RawRow, SupportTeamRow
from cutover.engine.plan_import import build_plan

IST = ZoneInfo("Asia/Kolkata")


def task(sheet_row: int, task_id: str | None, name: str = "Task", **values) -> RawRow:
    base = {
        "task_id": task_id,
        "task_name": name,
        "system": "S4",
        "phase": "Tech Cutover",
        "status": "Not Started",
        "assigned_to": "Asha",
        "start_date": datetime(2026, 12, 5),
        "start_time": time(8, 0),
        "duration": "1h",
    }
    base.update(values)
    merged = base.pop("_merged", False)
    cont = base.pop("_cont", False)
    return RawRow(sheet_row=sheet_row, values=base, merged=merged, merge_continuation=cont)


def header(sheet_row: int, label: str, **values) -> RawRow:
    return RawRow(sheet_row=sheet_row, values={"task_name": label, **values})


def build(rows, strict=False, people=(), teams=(), notes=()):
    data = PlanData(source="test", rows=list(rows), people=list(people), support_teams=list(teams), notes=list(notes))
    return build_plan(data, tz=IST, day_hours=24, strict=strict)


def codes(items):
    return [i.code for i in items]


def by_id(result):
    return {t.task_id: t for t in result.tasks}


# --- classification -----------------------------------------------------------


def test_headers_set_section_for_following_tasks():
    r = build([header(2, "Block A"), task(3, "T1"), header(4, "Block B"), task(5, "T2")])
    t = by_id(r)
    assert t["T1"].section == "Block A" and t["T2"].section == "Block B"
    assert r.report.counts["headers"] == 2 and r.report.counts["tasks"] == 2


def test_header_ignores_stream_team_duration_but_warns_on_stray_duration():
    rows = [
        header(2, "With stream", stream="E2E- Interco"),
        header(3, "With team", team="Finance"),
        header(4, "With duration", duration="0.5h"),
        task(5, "T1"),
    ]
    r = build(rows)
    assert r.report.counts["headers"] == 3 and r.report.counts["invalid"] == 0
    stray = [w for w in r.report.warnings if w.code == "header_stray_duration"]
    assert [w.sheet_row for w in stray] == [4]


def test_row_without_id_but_task_data_is_invalid():
    r = build([task(2, "T1"), task(3, None, name="Orphan task")])
    assert r.report.counts["invalid"] == 1
    err = [e for e in r.report.errors if e.code == "missing_task_id"]
    assert len(err) == 1 and err[0].sheet_row == 3 and "Orphan task" in err[0].message
    assert set(by_id(r)) == {"T1"}


def test_merge_continuation_adds_extra_team_and_warns():
    rows = [
        task(2, "T1", team="E2E- Interco", _merged=True),
        RawRow(sheet_row=3, values={"team": "Finance"}, merged=True, merge_continuation=True),
        task(4, "T2"),
    ]
    r = build(rows)
    t1 = by_id(r)["T1"]
    assert t1.team == "E2E- Interco" and t1.extra_teams == ["Finance"]
    assert r.report.counts["continuation_rows"] == 1 and r.report.counts["headers"] == 0
    assert "merged_cells" in codes(r.report.warnings)
    assert "extra_team" in codes(r.report.warnings)


def test_blank_rows_skipped():
    r = build([RawRow(sheet_row=2, values={"row_no": 7}), task(3, "T1")])
    assert r.report.counts["blank_rows"] == 1 and r.report.counts["tasks"] == 1


# --- field rules --------------------------------------------------------------


def test_planned_end_from_duration_when_end_missing():
    t = by_id(build([task(2, "T1", duration="1.5d")]))["T1"]
    assert t.planned_start == datetime(2026, 12, 5, 8, 0, tzinfo=IST)
    assert t.planned_end == t.planned_start + timedelta(days=1.5)
    assert t.duration_minutes == 2160


def test_explicit_end_wins_over_duration():
    t = by_id(build([task(2, "T1", end_date=datetime(2026, 12, 6), end_time=time(10, 0))]))["T1"]
    assert t.planned_end == datetime(2026, 12, 6, 10, 0, tzinfo=IST)


def test_end_before_start_warns():
    r = build([task(2, "T1", end_date=datetime(2026, 12, 4), end_time=time(10, 0))])
    assert "end_before_start" in codes(r.report.warnings)


def test_blank_status_defaults_with_warning():
    r = build([task(2, "T1", status=None)])
    assert by_id(r)["T1"].status == "Not Started"
    assert "blank_status" in codes(r.report.warnings)


def test_missing_assignee_and_start_warn():
    r = build([task(2, "T1", assigned_to=None, start_date=None, start_time=None)])
    c = codes(r.report.warnings)
    assert "missing_assignee" in c and "missing_planned_start" in c
    assert by_id(r)["T1"].planned_start is None and by_id(r)["T1"].planned_end is None


def test_bad_duration_warns_and_is_none():
    r = build([task(2, "T1", duration="soon")])
    assert by_id(r)["T1"].duration_minutes is None
    assert "bad_duration" in codes(r.report.warnings)


def test_duplicate_names_warn_case_insensitively():
    r = build([task(2, "T1", name="Create Trading Partner"), task(3, "T2", name=" create trading  partner")])
    dup = [w for w in r.report.warnings if w.code == "duplicate_task_name"]
    assert len(dup) == 1 and "T1" in dup[0].message and "T2" in dup[0].message


def test_critical_and_emails_and_people_lookup():
    people = [PersonRow(sheet_row=2, email="Asha@Example.com", name="Asha", manager_email="boss@example.com")]
    rows = [
        task(2, "T1", critical="Y", backup="Ravi", backup_email="ravi@example.com"),
        task(3, "T2", assigned_to="Unknown Person", primary_email="not-an-email"),
    ]
    r = build(rows, people=people)
    t = by_id(r)
    assert t["T1"].critical is True and t["T2"].critical is False
    assert t["T1"].primary_email == "asha@example.com"  # resolved from People by name
    assert t["T1"].backup_email == "ravi@example.com"
    assert t["T2"].primary_email is None
    assert "bad_email" in codes(r.report.warnings)
    assert r.people[0].email == "asha@example.com"


def test_people_and_support_team_validation():
    people = [PersonRow(2, "a@example.com", "A"), PersonRow(3, None, "NoMail"), PersonRow(4, "A@example.com", "Dup")]
    teams = [SupportTeamRow(2, "basis", "basis@example.com"), SupportTeamRow(3, None, "x@example.com")]
    r = build([task(2, "T1")], people=people, teams=teams)
    assert [p.email for p in r.people] == ["a@example.com"]
    assert [s.key for s in r.support_teams] == ["basis"]
    c = codes(r.report.warnings)
    assert "person_missing_email" in c and "duplicate_person" in c and "support_team_incomplete" in c


def test_people_roles_canonical_and_lead_stream():
    """FR-11 escalation contacts come from People role/stream; bad roles are warned, never guessed."""
    people = [PersonRow(2, "l@example.com", "L", role="  workstream   LEAD ", stream=" Basis "),
              PersonRow(3, "b@example.com", "B", role="LEADERSHIP"),
              PersonRow(4, "x@example.com", "X", role="Boss of bosses"),
              PersonRow(5, "n@example.com", "N", role="Workstream Lead")]
    r = build([task(2, "T1")], people=people)
    got = {p.email: (p.role, p.stream) for p in r.people}
    assert got["l@example.com"] == ("Workstream Lead", "Basis")
    assert got["b@example.com"] == ("Leadership", None)
    assert got["x@example.com"] == ("Boss of bosses", None)
    c = codes(r.report.warnings)
    assert c.count("unknown_role") == 1 and c.count("lead_without_stream") == 1


def test_source_notes_become_warnings():
    r = build([task(2, "T1")], notes=["Optional sheet 'People' not found"])
    assert "source_note" in codes(r.report.warnings)


# --- dependencies and quarantine ----------------------------------------------


def test_valid_dependencies():
    r = build([task(2, "A"), task(3, "B", predecessors="A"), task(4, "C", predecessors="A; B")])
    assert sorted(r.deps) == [("B", "A"), ("C", "A"), ("C", "B")]
    assert r.report.counts["dependencies"] == 3
    assert not any(t.quarantined for t in r.tasks)
    assert r.report.ok


def test_unknown_predecessor_quarantines_task_and_dependents():
    rows = [task(2, "A", predecessors="GHOST"), task(3, "B", predecessors="A"), task(4, "C"), task(5, "D", predecessors="B")]
    r = build(rows)
    t = by_id(r)
    assert t["A"].quarantined and "GHOST" in t["A"].quarantine_reason
    assert t["B"].quarantined and "A" in t["B"].quarantine_reason
    assert t["D"].quarantined
    assert not t["C"].quarantined
    assert r.report.ok  # lenient mode imports the rest
    assert r.report.counts["quarantined"] == 3
    assert set(r.report.quarantined) == {"A", "B", "D"}
    assert "unknown_predecessor" in codes(r.report.errors)
    assert ("B", "A") in r.deps  # known edges kept so the picture stays complete


def test_cycle_quarantines_members_and_dependents():
    rows = [task(2, "A", predecessors="C"), task(3, "B", predecessors="A"), task(4, "C", predecessors="B"), task(5, "D", predecessors="A"), task(6, "E")]
    r = build(rows)
    t = by_id(r)
    assert all(t[x].quarantined for x in "ABCD") and not t["E"].quarantined
    assert "cycle" in t["A"].quarantine_reason
    assert len([e for e in r.report.errors if e.code == "dependency_cycle"]) == 1


def test_self_dependency_is_a_cycle():
    r = build([task(2, "A", predecessors="A")])
    assert by_id(r)["A"].quarantined


def test_case_only_predecessor_mismatch_resolves_with_warning():
    r = build([task(2, "TS-Basis-001"), task(3, "B", predecessors="ts-basis-001")])
    assert r.deps == [("B", "TS-Basis-001")]
    assert "predecessor_case_mismatch" in codes(r.report.warnings)
    assert not by_id(r)["B"].quarantined


def test_duplicate_task_id_keeps_first_quarantined_and_rejects_rest():
    rows = [task(2, "A", name="First"), task(3, "a", name="Second"), task(4, "B", predecessors="A")]
    r = build(rows)
    t = by_id(r)
    assert t["A"].name == "First" and t["A"].quarantined
    assert "a" not in t
    assert t["B"].quarantined
    assert "duplicate_task_id" in codes(r.report.errors)
    assert r.report.counts["invalid"] == 1


def test_strict_mode_fails_on_bad_predecessor():
    r = build([task(2, "A", predecessors="GHOST"), task(3, "B")], strict=True)
    assert not r.report.ok and "IMPORT_STRICT" in r.report.fatal
    assert r.tasks == [] and r.deps == []


def test_strict_mode_fails_on_cycle():
    r = build([task(2, "A", predecessors="B"), task(3, "B", predecessors="A")], strict=True)
    assert not r.report.ok


def test_strict_mode_passes_clean_plan():
    r = build([task(2, "A"), task(3, "B", predecessors="A")], strict=True)
    assert r.report.ok and len(r.tasks) == 2


def test_missing_required_columns_is_fatal():
    data = PlanData(source="test", rows=[task(2, "A")], missing_required=["Predecessors"])
    r = build_plan(data, tz=IST, day_hours=24, strict=False)
    assert not r.report.ok and "Predecessors" in r.report.fatal and r.tasks == []


# --- Assigned To holding an email address ----------------------------------------


def test_assigned_to_email_used_as_primary_email_with_warning():
    r = build([task(2, "T1", assigned_to=" Tester1@Example.com ")])
    t = by_id(r)["T1"]
    assert t.primary_email == "tester1@example.com"
    w = [x for x in r.report.warnings if x.code == "assignee_is_email"]
    assert len(w) == 1 and w[0].task_id == "T1" and "Primary Email" in w[0].message
    assert "missing_assignee" not in codes(r.report.warnings)


def test_explicit_primary_email_wins_over_assigned_to_email():
    r = build([task(2, "T1", assigned_to="a@example.com", primary_email="b@example.com")])
    assert by_id(r)["T1"].primary_email == "b@example.com"
    w = [x for x in r.report.warnings if x.code == "assignee_is_email"]
    assert len(w) == 1 and "b@example.com" in w[0].message


def test_assigned_to_name_still_uses_people_lookup():
    people = [PersonRow(sheet_row=2, email="asha@example.com", name="Asha")]
    r = build([task(2, "T1", assigned_to="Asha")], people=people)
    assert by_id(r)["T1"].primary_email == "asha@example.com"
    assert "assignee_is_email" not in codes(r.report.warnings)


def test_assigned_to_malformed_email_is_just_a_name():
    r = build([task(2, "T1", assigned_to="someone@")])
    assert by_id(r)["T1"].primary_email is None
    assert "assignee_is_email" not in codes(r.report.warnings)
