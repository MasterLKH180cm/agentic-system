"""Observable business outcomes for the published office tool interfaces."""

from copy import deepcopy

import pytest
from pydantic import ValidationError, validate_call

from agentic.business_office import TOOLS

pytestmark = pytest.mark.unit
CASES = {fn.__name__: (validate_call(fn, config={"strict": True}), sample) for _, fn, sample in TOOLS}


def call(name, **changes):
    fn, example = CASES[name]
    return fn(**(deepcopy(example) | changes))


def test_calendar_intersects_all_busy_blocks_and_preserves_end_boundary():
    busy = [{"start_minute": start, "end_minute": end} for start, end in
            [(100, 110), (625, 640), (680, 700), (620, 625), (610, 630), (690, 695), (800, 820)]]
    result = call("calendar_find_slots", busy=busy, duration_minutes=20)
    assert result["slots"] == [
        {"start_minute": 540, "end_minute": 560},
        {"start_minute": 640, "end_minute": 660},
        {"start_minute": 700, "end_minute": 720},
    ]
    assert call("calendar_find_slots", busy=[{"start_minute": 0, "end_minute": 1440}])["slots"] == []
    assert call("calendar_find_slots", busy=[], duration_minutes=180)["slots"] == [
        {"start_minute": 540, "end_minute": 720}]


def test_minutes_preserve_decisions_owners_and_chronological_actions():
    result = call("meeting_minutes", decisions=["Approve phase one"], actions=[
        {"task": "Roll out", "owner": "Dev", "due_date": "2027-01-05"},
        {"task": "Inspect copy", "owner": "Design", "due_date": "2026-12-31"}])
    assert result == {
        "minutes": "Release review (2026-12-04)\n\nDecisions\n- Approve phase one\n\nAction items\n"
                   "- 2026-12-31 | Design | Inspect copy\n- 2027-01-05 | Dev | Roll out",
        "decision_count": 1, "action_count": 2}
    assert "Action items" not in call("meeting_minutes", decisions=["Approve"], actions=[])["minutes"]
    assert "Decisions" not in call("meeting_minutes")["minutes"]


def test_draft_formats_both_languages_preserving_paragraphs():
    assert call("draft_correspondence") == {
        "subject": "交貨確認", "body": "採購組 您好，\n\n請確認交貨日期。\n\n營運組 敬上", "state": "draft"}
    english = call("draft_correspondence", language="en", recipient="Alex", sender="Casey", paragraphs=["Hello", "Bye"])
    assert english["body"] == "Dear Alex,\n\nHello\n\nBye\n\nRegards,\nCasey"


@pytest.mark.parametrize(("old", "new"), [
    ("", "new\n"), ("old", ""), ("a\nb\n", "a\n"), ("x\r\n\r\nx", "x\n\r\nx\n"),
    ("案一\n保留\n案二\n保留", "保留\n新條款\n案二\n"), ("identical", "identical"),
])
def test_document_diff_can_reconstruct_exact_revised_text(old, new):
    result = call("compare_document_versions", previous=old, revised=new)
    previous_lines = old.splitlines(keepends=True)
    revised_lines = new.splitlines(keepends=True)
    for change in reversed(result["changes"]):
        start, end = change["previous_range"]
        new_start, new_end = change["revised_range"]
        assert "".join(previous_lines[start:end]) == change["old_text"]
        assert "".join(revised_lines[new_start:new_end]) == change["new_text"]
        previous_lines[start:end] = change["new_text"].splitlines(keepends=True)
    assert "".join(previous_lines) == new
    if old == new:
        assert result["changes"] == []


def test_approval_reports_missing_and_rejected_roles_separately():
    assert call("approval_readiness") == {"request_id": "REQ-12", "checklist_status": "awaiting_review",
                                           "pending_roles": ["finance"], "rejected_roles": []}
    result = call("approval_readiness", required_roles=["qa", "release", "finance"], reviews=[
        {"role": "qa", "decision": "rejected"}, {"role": "release", "decision": "pending"}])
    assert result["checklist_status"] == "rejected"
    assert result["pending_roles"] == ["release", "finance"] and result["rejected_roles"] == ["qa"]
    assert call("approval_readiness", required_roles=["owner"])["checklist_status"] == "reviews_complete"


def test_onboarding_uses_calendar_days_including_leap_day():
    result = call("onboarding_schedule", start_date="2028-03-01", milestones=[
        {"task": "Badge pickup", "owner": "Reception", "offset_days": 0},
        {"task": "Configure laptop", "owner": "IT", "offset_days": -1}])
    assert result["schedule"] == [{"due_date": "2028-02-29", "task": "Configure laptop", "owner": "IT"},
                                   {"due_date": "2028-03-01", "task": "Badge pickup", "owner": "Reception"}]


def test_release_notes_preserve_traceability_and_feature_order():
    result = call("release_notes", changes=[
        {"reference": "PR-1", "category": "maintenance", "summary": "Refresh dependencies"},
        {"reference": "PR-3", "category": "feature", "summary": "Change report"},
        {"reference": "PR-2", "category": "breaking", "summary": "Rename date field"}])
    assert result["changes"] == 3
    assert result["release_notes"] == ("v1.2\n\nBreaking\n- Rename date field (PR-2)\n\nFeature\n"
                                       "- Change report (PR-3)\n\nMaintenance\n- Refresh dependencies (PR-1)")


def test_acceptance_coverage_reports_uncovered_and_conflicting_results():
    requirements = ["REQ-1", "REQ-2", "REQ-3", "REQ-4"]
    evidence = [{"test_id": key, "requirement": req, "outcome": outcome} for key, req, outcome in [
        ("T-1", "REQ-1", "passed"), ("T-2", "REQ-1", "failed"), ("T-1", "REQ-2", "blocked"),
        ("T-2", "REQ-2", "passed"), ("T-1", "REQ-4", "passed")]]
    result = call("acceptance_coverage", requirements=requirements, evidence=evidence)
    assert not result["all_passed"]
    assert [(row["requirement"], row["status"]) for row in result["requirements"]] == [
        ("REQ-1", "failed"), ("REQ-2", "blocked"), ("REQ-3", "uncovered"), ("REQ-4", "passed")]
    assert result["requirements"][0]["tests"] == {"T-1": "passed", "T-2": "failed"}
    assert call("acceptance_coverage", requirements=["R-1"])["all_passed"]


def test_contract_tracker_counts_only_outstanding_overdue_and_preserves_source():
    records = [{"clause": clause, "owner": "Counsel", "obligation": "Follow up", "due_date": day, "complete": complete}
               for clause, day, complete in [("A", "2026-12-07", False), ("B", "2026-12-01", True),
                                              ("C", "2026-12-01", False), ("D", "2026-12-04", False)]]
    result = call("contract_deadlines", obligations=records)
    assert result["overdue_count"] == 1
    assert [(r["clause"], r["days_to_due"], r["status"]) for r in result["obligations"]] == [
        ("C", -3, "overdue"), ("D", 0, "due_today"), ("A", 3, "upcoming"), ("B", -3, "complete")]


def test_service_queue_uses_target_date_and_id_as_tie_breakers():
    records = [{"ticket_id": tid, "urgency": urgency, "target_date": day, "owner": owner} for tid, urgency, day, owner
               in [("T-1", "high", "2026-12-02", "Jan"), ("T-3", "critical", "2026-12-04", "Jan"),
                   ("T-2", "critical", "2026-12-04", "Kit"), ("T-0", "critical", "2026-12-01", "Kit")]]
    result = call("service_queue", tickets=records)
    assert [(t["ticket_id"], t["overdue"]) for t in result["queue"]] == [
        ("T-0", True), ("T-2", False), ("T-3", False), ("T-1", True)]
    assert result["load_by_owner"] == {"Kit": 2, "Jan": 2}
    assert call("service_queue", tickets=[])["queue"] == []


@pytest.mark.parametrize(("name", "patch"), [
    ("calendar_find_slots", {"busy": [{"start_minute": 80, "end_minute": 80}]}),
    ("calendar_find_slots", {"duration_minutes": True}),
    ("calendar_find_slots", {"busy": [{"start_minute": -1, "end_minute": 3}]}),
    ("calendar_find_slots", {"busy": [{"start_minute": 0, "end_minute": 1}] * 81}),
    ("meeting_minutes", {"meeting": "  "}), ("meeting_minutes", {"actions": [], "decisions": []}),
    ("meeting_minutes", {"meeting_date": "2026-02-29"}),
    ("meeting_minutes", {"meeting_date": "2026-W10-1"}),
    ("draft_correspondence", {"subject": "Notice\nCC anyone"}), ("draft_correspondence", {"language": "unknown"}),
    ("draft_correspondence", {"paragraphs": ["a" * 401]}),
    ("compare_document_versions", {"previous": "\n" * 81}), ("compare_document_versions", {"revised": "a" * 2401}),
    ("approval_readiness", {"reviews": [{"role": "board", "decision": "approved"}]}),
    ("approval_readiness", {"required_roles": ["owner", "owner"]}),
    ("approval_readiness", {"reviews": [{"role": "owner", "decision": "approved"}] * 2}),
    ("onboarding_schedule", {"start_date": "0001-01-01"}),
    ("onboarding_schedule", {"milestones": [{"task": "Intro", "owner": "HR", "offset_days": 0, "grant": True}]}),
    ("release_notes", {"changes": [{"reference": "fix-1", "category": "fix", "summary": "Repaired"}] * 2}),
    ("acceptance_coverage", {"requirements": ["R-2"]}),
    ("acceptance_coverage", {"evidence": [{"requirement": "R-1", "test_id": "T", "outcome": "passed"}] * 2}),
    ("contract_deadlines", {"obligations": []}),
    ("service_queue", {"tickets": [{"ticket_id": "DUP", "owner": "HR", "urgency": "low", "target_date": "2026-01-01"}] * 2}),
])
def test_invalid_inputs_and_ambiguous_records_are_rejected(name, patch):
    with pytest.raises((ValidationError, ValueError)):
        call(name, **patch)
