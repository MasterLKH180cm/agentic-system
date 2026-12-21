"""Dependency-free trace contract shared by RAGs and agentic-system."""
import re


def span_kind(operation: str) -> str:
    return {"model.request": "LLM", "workflow.step": "TOOL", "/query": "RETRIEVER"}.get(operation, "CHAIN")


def parse_parent(value: str | None) -> tuple[str, str, bool] | None:
    """Accept version 00 with nonzero IDs. Never retain an unparsed header."""
    if not isinstance(value, str) or len(value) != 55:
        return None
    match = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})", value)
    if not match:
        return None
    trace_id, span_id, flags = match.groups()
    if not int(trace_id, 16) or not int(span_id, 16):
        return None
    return trace_id, span_id, bool(int(flags, 16) & 1)
