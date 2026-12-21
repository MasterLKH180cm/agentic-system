"""Stateless business tools for office teams, service desks and software delivery."""

from collections import Counter
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator


def _single_line(text: str) -> str:
    if len(text.splitlines()) != 1 or any(not char.isprintable() for char in text):
        raise ValueError("Provide one printable line of text")
    return text


def _iso_day(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Provide a calendar date in YYYY-MM-DD form") from None
    if parsed.isoformat() != value:
        raise ValueError("Provide a calendar date in YYYY-MM-DD form")
    return value


Label = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=96),
                  AfterValidator(_single_line)]
Note = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=400)]
Day = Annotated[str, Field(strict=True, min_length=10, max_length=10), AfterValidator(_iso_day)]
Minute = Annotated[int, Field(strict=True, ge=0, le=1440)]
Document = Annotated[str, Field(strict=True, max_length=2400)]
Labels = Annotated[list[Label], Field(min_length=1, max_length=24)]
Notes = Annotated[list[Note], Field(min_length=1, max_length=16)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TimeBlock(_Record):
    start_minute: Minute
    end_minute: Minute

    @model_validator(mode="after")
    def check_range(self):
        if self.end_minute <= self.start_minute:
            raise ValueError("The end minute must follow the start minute")
        return self


def calendar_find_slots(day_utc: Day, working_window: TimeBlock,
                        busy: Annotated[list[TimeBlock], Field(max_length=80)],
                        duration_minutes: Annotated[int, Field(strict=True, ge=1, le=1440)]) -> dict[str, Any]:
    """Find the earliest meeting slot in each common free interval on one UTC date. Pool all attendees' busy intervals."""
    cursor = working_window.start_minute
    slots = []
    for block in sorted(busy, key=lambda item: item.start_minute):
        if block.start_minute >= working_window.end_minute:
            break
        if block.start_minute - cursor >= duration_minutes:
            slots.append({"start_minute": cursor, "end_minute": cursor + duration_minutes})
        cursor = max(cursor, block.end_minute)
    if working_window.end_minute - cursor >= duration_minutes:
        slots.append({"start_minute": cursor, "end_minute": cursor + duration_minutes})
    return {"day_utc": day_utc, "duration_minutes": duration_minutes, "slots": slots}


class ActionItem(_Record):
    task: Note
    owner: Label
    due_date: Day


def meeting_minutes(meeting: Label, meeting_date: Day,
                    decisions: Annotated[list[Note], Field(max_length=12)],
                    actions: Annotated[list[ActionItem], Field(max_length=16)]) -> dict[str, Any]:
    """Prepare minutes from recorded decisions and assigned actions. List actions by due date then owner."""
    if not decisions and not actions:
        raise ValueError("Supply at least one decision or assigned action")
    ordered = sorted(actions, key=lambda action: (action.due_date, action.owner))
    lines = [f"{meeting} ({meeting_date})"]
    if decisions:
        lines.extend(["", "Decisions", *("- " + decision for decision in decisions)])
    if ordered:
        lines.extend(["", "Action items", *(f"- {action.due_date} | {action.owner} | {action.task}"
                                             for action in ordered)])
    return {"minutes": "\n".join(lines), "decision_count": len(decisions), "action_count": len(actions)}


def draft_correspondence(recipient: Label, subject: Label, paragraphs: Notes, sender: Label,
                         language: Literal["en", "zh-TW"]) -> dict[str, Any]:
    """Format supplied paragraphs as an English or Traditional Chinese letter draft for review."""
    greeting = f"{recipient} 您好\N{FULLWIDTH COMMA}" if language == "zh-TW" else f"Dear {recipient},"
    closing = "敬上" if language == "zh-TW" else "Regards,"
    signature = f"{sender} {closing}" if language == "zh-TW" else f"{closing}\n{sender}"
    return {"subject": subject, "body": "\n\n".join((greeting, *paragraphs, signature)), "state": "draft"}


def compare_document_versions(previous: Document, revised: Document) -> dict[str, Any]:
    """Compare up to 80 lines in each text. Edits use zero-based, end-exclusive line ranges and preserve line endings."""
    old_lines, new_lines = previous.splitlines(keepends=True), revised.splitlines(keepends=True)
    if max(len(old_lines), len(new_lines)) > 80:
        raise ValueError("Provide no more than 80 lines per document")
    matcher = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    changes = [
        {"change": tag, "previous_range": [i, j], "revised_range": [k, m],
         "old_text": "".join(old_lines[i:j]), "new_text": "".join(new_lines[k:m])}
        for tag, i, j, k, m in matcher.get_opcodes() if tag != "equal"
    ]
    return {"previous_lines": len(old_lines), "revised_lines": len(new_lines), "changes": changes}


class ReviewDecision(_Record):
    role: Label
    decision: Literal["pending", "approved", "rejected"]


def _unique(values: list[str], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"Duplicate {label}")


def approval_readiness(request_id: Label, required_roles: Labels,
                       reviews: Annotated[list[ReviewDecision], Field(max_length=24)]) -> dict[str, Any]:
    """Report pending and rejected reviewers for a request using a supplied review snapshot. Produces a checklist."""
    _unique(required_roles, "required role")
    _unique([review.role for review in reviews], "review role")
    decisions = {review.role: review.decision for review in reviews}
    if decisions.keys() - set(required_roles):
        raise ValueError("Review role is outside the required roles")
    pending = [role for role in required_roles if decisions.get(role, "pending") == "pending"]
    rejected = [role for role in required_roles if decisions.get(role) == "rejected"]
    state = "rejected" if rejected else "awaiting_review" if pending else "reviews_complete"
    return {"request_id": request_id, "checklist_status": state, "pending_roles": pending, "rejected_roles": rejected}


class Milestone(_Record):
    task: Label
    owner: Label
    offset_days: Annotated[int, Field(strict=True, ge=-90, le=365)]


def onboarding_schedule(start_date: Day,
                        milestones: Annotated[list[Milestone], Field(min_length=1, max_length=24)]) -> dict[str, Any]:
    """Build a dated onboarding checklist from signed calendar-day offsets relative to the employee start date."""
    start = date.fromisoformat(start_date)
    schedule = []
    for item in sorted(milestones, key=lambda item: item.offset_days):
        try:
            due = start + timedelta(days=item.offset_days)
        except OverflowError:
            raise ValueError("A milestone date falls outside the supported calendar") from None
        schedule.append({"due_date": due.isoformat(), "task": item.task, "owner": item.owner})
    return {"start_date": start_date, "schedule": schedule}


class DeliveryChange(_Record):
    reference: Label
    category: Literal["breaking", "feature", "fix", "maintenance"]
    summary: Note


def release_notes(version: Label, changes: Annotated[list[DeliveryChange], Field(min_length=1, max_length=24)]) -> dict[str, Any]:
    """Produce release notes grouped by change category, preserving the supplied issue or PR reference for each entry."""
    _unique([item.reference for item in changes], "change reference")
    lines = [version]
    for category in ("breaking", "feature", "fix", "maintenance"):
        entries = [f"- {item.summary} ({item.reference})" for item in changes if item.category == category]
        if entries:
            lines.extend(["", category.title(), *entries])
    return {"release_notes": "\n".join(lines), "changes": len(changes)}


class AcceptanceEvidence(_Record):
    requirement: Label
    test_id: Label
    outcome: Literal["passed", "failed", "blocked"]


def acceptance_coverage(requirements: Labels,
                        evidence: Annotated[list[AcceptanceEvidence], Field(max_length=48)]) -> dict[str, Any]:
    """Map requirements to recorded test outcomes. Failed takes precedence over blocked; uncovered requirements stay visible."""
    _unique(requirements, "requirement")
    grouped = {requirement: {} for requirement in requirements}
    for item in evidence:
        if item.requirement not in grouped:
            raise ValueError("Unknown requirement in test evidence")
        results = grouped[item.requirement]
        if item.test_id in results:
            raise ValueError("Duplicate test for a requirement")
        results[item.test_id] = item.outcome
    rows = []
    for requirement, results in grouped.items():
        outcomes = results.values()
        status = next((value for value in ("failed", "blocked", "passed") if value in outcomes), "uncovered")
        rows.append({"requirement": requirement, "status": status, "tests": results})
    return {"requirements": rows, "all_passed": all(row["status"] == "passed" for row in rows)}


class Obligation(_Record):
    clause: Label
    obligation: Note
    owner: Label
    due_date: Day
    complete: Annotated[bool, Field(strict=True)]


def contract_deadlines(as_of: Day,
                       obligations: Annotated[list[Obligation], Field(min_length=1, max_length=24)]) -> dict[str, Any]:
    """Track user-supplied contract obligations, due dates, owners and source clause references as of a specified date."""
    today = date.fromisoformat(as_of)
    entries = []
    for item in sorted(obligations, key=lambda item: (item.complete, item.due_date)):
        days = (date.fromisoformat(item.due_date) - today).days
        if item.complete:
            status = "complete"
        elif days == 0:
            status = "due_today"
        else:
            status = "overdue" if days < 0 else "upcoming"
        entries.append({**item.model_dump(exclude={"complete"}), "days_to_due": days, "status": status})
    return {"as_of": as_of, "obligations": entries, "overdue_count": sum(row["status"] == "overdue" for row in entries)}


class ServiceTicket(_Record):
    ticket_id: Label
    urgency: Literal["critical", "high", "normal", "low"]
    target_date: Day
    owner: Label


def service_queue(as_of: Day, tickets: Annotated[list[ServiceTicket], Field(max_length=48)]) -> dict[str, Any]:
    """Order open service tickets by urgency, target date and ID. Flag overdue targets and count assigned tickets by owner."""
    _unique([item.ticket_id for item in tickets], "ticket ID")
    priority = {"critical": 0, "high": 1, "normal": 2, "low": 3}
    ordered = sorted(tickets, key=lambda item: (priority[item.urgency], item.target_date, item.ticket_id))
    return {"as_of": as_of, "queue": [{**item.model_dump(), "overdue": item.target_date < as_of} for item in ordered],
            "load_by_owner": dict(Counter(item.owner for item in tickets))}


TOOLS = (
    ("office", calendar_find_slots, {"day_utc": "2026-12-07", "working_window": {"start_minute": 540, "end_minute": 720},
                                     "busy": [{"start_minute": 600, "end_minute": 630}], "duration_minutes": 30}),
    ("office", meeting_minutes, {"meeting": "Release review", "meeting_date": "2026-12-04", "decisions": [],
                                 "actions": [{"task": "Prepare checklist", "owner": "QA", "due_date": "2026-12-07"}]}),
    ("documents", draft_correspondence, {"recipient": "採購組", "subject": "交貨確認", "paragraphs": ["請確認交貨日期。"],
                                         "sender": "營運組", "language": "zh-TW"}),
    ("documents", compare_document_versions, {"previous": "Ship Monday.\n", "revised": "Ship Friday.\n"}),
    ("administration", approval_readiness, {"request_id": "REQ-12", "required_roles": ["owner", "finance"],
                                            "reviews": [{"role": "owner", "decision": "approved"}]}),
    ("hr", onboarding_schedule, {"start_date": "2026-12-07",
                                 "milestones": [{"task": "Prepare laptop", "owner": "IT", "offset_days": -2}]}),
    ("software", release_notes, {"version": "v1.2", "changes": [{"reference": "PR-15", "category": "fix",
                                                                  "summary": "Retain draft after refresh"}]}),
    ("software", acceptance_coverage, {"requirements": ["R-1", "R-2"], "evidence": [
        {"requirement": "R-1", "test_id": "T-1", "outcome": "passed"}]}),
    ("legal", contract_deadlines, {"as_of": "2026-12-04", "obligations": [{"clause": "§4.2", "obligation": "Send notice",
                                     "owner": "Legal ops", "due_date": "2026-12-10", "complete": False}]}),
    ("service", service_queue, {"as_of": "2026-12-04", "tickets": [{"ticket_id": "T-4", "urgency": "high",
                                      "target_date": "2026-12-03", "owner": "Support"}]}),
)
