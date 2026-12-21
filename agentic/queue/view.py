"""Operator-selected queue class and initial wait from an authorized run snapshot."""
from datetime import UTC, datetime

from agentic.queue.scheduler import queue_wait_seconds

TERMINAL = {"completed", "failed", "cancelled"}


def queue_summary(run: dict, *, can_write: bool, now: datetime | None = None) -> dict:
    status = run["status"]
    active = [step["id"] for step in run["steps"] if step["status"] == "leased" and status not in TERMINAL]
    stage = "waiting_for_step" if status == "running" and not active else status
    entered = run["created_at"]
    dispatched = run["first_dispatched_at"]
    if dispatched:
        end = dispatched
    elif status == "queued":
        end = now or datetime.now(UTC)
    elif status == "cancelled" and not run["first_claimed_at"]:
        end = run["updated_at"]
    else:
        # Older imported work can lack the original dispatch event.
        end = None
    wait = queue_wait_seconds(entered, end)
    return {"class": run["queue_class"], "stage": stage, "entered_at": entered,
            "first_dispatched_at": dispatched, "first_claimed_at": run["first_claimed_at"],
            "updated_at": run["updated_at"], "wait_seconds": wait, "active_steps": active, "can_cancel": can_write and status not in TERMINAL}
