"""Shared workflow storage errors and timestamps."""

from datetime import datetime, timezone


class BudgetExceeded(ValueError):
    """A request was stopped before exceeding the configured reservation budget."""


class QueueFull(ValueError):
    pass


class LeaseLost(RuntimeError):
    pass


class MCPRevisionConflict(ValueError):
    """A configuration was changed or deleted since the caller last read it."""


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()
