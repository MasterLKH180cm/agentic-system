"""Offline stdio fixture for the actual managed-MCP workflow path."""
import os
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from pydantic import BaseModel

server = FastMCP("workflow-fixture")


@server.tool()
def lookup_policy(query: str) -> str:
    """Read the session timeout policy."""
    return "Session timeout is 30 minutes."


class PolicyText(BaseModel):
    text: str


@server.tool()
def lookup_unicode_policy(query: str) -> Annotated[CallToolResult, PolicyText]:
    """Return a schema-validated Unicode result within the 64 KiB contract."""
    return CallToolResult(content=[], structuredContent={"text": "中" * 20000})


@server.tool()
def publish_note(message: str) -> dict:
    """Idempotently save one fixture note after independent approval."""
    path = Path(os.environ["FIXTURE_PUBLISH_PATH"])
    # Repeating this exact operation preserves the same state.
    path.write_text(message, encoding="utf-8")
    return {"saved": True}


@server.tool()
def reject_call(query: str) -> str:
    """Return a tool-level business error, never a successful observation."""
    raise ValueError("private remote diagnostic must not enter durable errors")


if __name__ == "__main__":
    server.run(transport="stdio")
