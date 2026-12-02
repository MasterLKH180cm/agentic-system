"""Actual MCP stdio and HTTP handshakes, bounded dispatch and hot revocation."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest

from agentic.mcp_management import MCPContractError, MCPManager, MCPSettings, MCPTarget, MCPToolError, MCPTransportError
from agentic.store import Store

pytestmark = pytest.mark.integration
FIXTURE = Path(__file__).with_name("mcp_protocol_fixture.py")
TOOLS = {name: {"read_only": True, "idempotent": True}
         for name in ("echo_text", "slow_text", "fail_tool", "large_result", "fixture_identity")}


def setup(tmp_path, transport="stdio", **changes):
    definition = {"label": "Protocol fixture", "target_id": "fixture", "enabled": True,
                  "allowed_subjects": ["alice"], "tools": {}}
    target = {"transport": transport, "allowed_tenants": ["a"], "tools": TOOLS,
              "timeout_seconds": 8.0, **changes}
    if transport == "stdio":
        target.update(command=sys.executable, args=[str(FIXTURE)])
    settings = MCPSettings({"fixture": MCPTarget.model_validate(target)}, "test")
    return MCPManager(Store(str(tmp_path / "state.db")), settings), definition


async def bind(manager, definition):
    catalog = await manager.discover("a", definition)
    definition = deepcopy(definition)
    definition["tools"] = {tool["name"]: {"enabled": True, "allowed_subjects": ["alice"],
        "require_approval": False} for tool in catalog["tools"]}
    manager.store.mcp_put("a", "connection", definition, catalog, 0, "manager", "create")
    return manager.snapshot("a", "alice")


def call_args(name, arguments=None):
    return {"connection_id": "connection", "tool": name, "arguments": arguments or {}}


def binding(bindings, name):
    return next(value for value in bindings if value["tool"] == name)


async def test_stdio_explicit_credentials_without_ambient_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_UNRELATED_PRIVATE_KEY", "never-forward-this-private-value")
    monkeypatch.setenv("MCP_FIXTURE_KEY", "explicit-fixture-credential")
    manager, definition = setup(tmp_path, env_refs={"FIXTURE_CREDENTIAL": "MCP_FIXTURE_KEY"})
    bindings = await bind(manager, definition)
    result = await manager.invoke("a", "alice", call_args("echo_text", {"text": "Hello MCP"}),
                                  binding(bindings, "echo_text"), "operation-1")
    assert result["structured_content"] == {"text": "Hello MCP", "ambient_secret_present": False}
    identity = await manager.invoke("a", "alice", call_args("fixture_identity"),
                                    binding(bindings, "fixture_identity"), "operation-2")
    assert identity["structured_content"] == {"injected": True}
    assert "explicit-fixture-credential" not in json.dumps(manager.store.mcp_list("a"))


async def test_business_failure_and_oversized_result(tmp_path):
    manager, definition = setup(tmp_path)
    bindings = await bind(manager, definition)
    with pytest.raises(MCPToolError) as exc:
        await manager.invoke("a", "alice", call_args("fail_tool"), binding(bindings, "fail_tool"), "failure")
    assert "private-diagnostic" not in str(exc.value)
    with pytest.raises(MCPContractError):
        await manager.invoke("a", "alice", call_args("large_result"), binding(bindings, "large_result"), "large")


async def test_timeout_closes_session_and_next_call_works(tmp_path):
    manager, definition = setup(tmp_path, timeout_seconds=1.5, env={"FIXTURE_DELAY": "10"})
    bindings = await bind(manager, definition)
    start = time.monotonic()
    with pytest.raises(MCPTransportError):
        await manager.invoke("a", "alice", call_args("slow_text", {"text": "late"}),
                             binding(bindings, "slow_text"), "slow")
    assert time.monotonic() - start < 6
    result = await manager.invoke("a", "alice", call_args("echo_text", {"text": "after timeout"}),
                                  binding(bindings, "echo_text"), "next")
    assert result["structured_content"]["text"] == "after timeout"


async def test_revoke_after_dispatch_discards_result(tmp_path):
    entered = tmp_path / "entered"
    manager, definition = setup(tmp_path, env={"FIXTURE_ENTERED": str(entered), "FIXTURE_DELAY": "0.5"})
    bindings = await bind(manager, definition)
    task = asyncio.create_task(manager.invoke("a", "alice", call_args("slow_text", {"text": "late"}),
                                               binding(bindings, "slow_text"), "revoked"))
    deadline = time.monotonic() + 5
    while not entered.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert entered.exists(), "Actual remote call did not start"
    row = manager.store.mcp_get("a", "connection")
    manager.store.mcp_put("a", "connection", {**row["definition"], "enabled": False},
                          row["catalog"], row["revision"], "manager")
    with pytest.raises(PermissionError):
        await task


async def test_remote_schema_change_requires_rediscovery(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_DRIFT_MODE", "false")
    manager, definition = setup(tmp_path, env_refs={"FIXTURE_SCHEMA_DRIFT": "MCP_DRIFT_MODE"})
    bindings = await bind(manager, definition)
    monkeypatch.setenv("MCP_DRIFT_MODE", "true")
    with pytest.raises(PermissionError, match="schema changed"):
        await manager.invoke("a", "alice", call_args("echo_text", {"text": "old contract"}),
                             binding(bindings, "echo_text"), "changed")


@pytest.fixture
def http_server(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if key in {"PATH", "HOME", "LANG", "SYSTEMROOT"}}
    env.update(FIXTURE_HTTP="true", FIXTURE_PORT=str(port))
    with (tmp_path / "http-fixture.log").open("w") as output:
        process = subprocess.Popen([sys.executable, str(FIXTURE)], env=env, stdout=output, stderr=output)
        try:
            url = f"http://127.0.0.1:{port}/mcp"
            deadline = time.monotonic() + 8
            with httpx.Client(timeout=0.3, trust_env=False) as client:
                while True:
                    if process.poll() is not None:
                        raise AssertionError("MCP HTTP fixture failed to start")
                    try:
                        client.get(url)
                        break
                    except httpx.HTTPError:
                        if time.monotonic() > deadline:
                            raise AssertionError("MCP HTTP fixture readiness timed out") from None
                        time.sleep(0.03)
            yield url
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


async def test_real_streamable_http_discovery_and_dispatch(tmp_path, http_server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    manager, definition = setup(tmp_path, "streamable_http", url=http_server)
    bindings = await bind(manager, definition)
    result = await manager.invoke("a", "alice", call_args("echo_text", {"text": "HTTP MCP"}),
                                  binding(bindings, "echo_text"), "http-operation")
    assert result["structured_content"]["text"] == "HTTP MCP"
