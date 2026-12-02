"""Actual MCP SDK service for transport and revocation tests."""
import asyncio
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

server = FastMCP("protocol-fixture", host="127.0.0.1",
                 port=int(os.getenv("FIXTURE_PORT", "8769")), json_response=True)


class EchoResult(BaseModel):
    text: str
    ambient_secret_present: bool


class IdentityResult(BaseModel):
    injected: bool


@server.tool()
def echo_text(text: str) -> EchoResult:
    return EchoResult(text=text, ambient_secret_present=bool(os.getenv("AGENT_UNRELATED_PRIVATE_KEY")))


@server.tool()
async def slow_text(text: str) -> str:
    entered = os.getenv("FIXTURE_ENTERED")
    if entered:
        Path(entered).write_text("entered")
    await asyncio.sleep(float(os.getenv("FIXTURE_DELAY", "0.5")))
    return text


@server.tool()
def fail_tool() -> str:
    raise ValueError("upstream-private-diagnostic-never-returned")


@server.tool()
def large_result() -> str:
    return "x" * 70000


@server.tool()
def fixture_identity() -> IdentityResult:
    return IdentityResult(injected=bool(os.getenv("FIXTURE_CREDENTIAL")))


if os.getenv("FIXTURE_SCHEMA_DRIFT") == "true":
    tool = server._tool_manager.get_tool("echo_text")
    tool.parameters["properties"]["text"]["maxLength"] = 4

if __name__ == "__main__":
    server.run(transport="streamable-http" if os.getenv("FIXTURE_HTTP") == "true" else "stdio")
