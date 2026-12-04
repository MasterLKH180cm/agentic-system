"""Real MCP registration/calls against an authenticated local HTTP fixture."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from agentic import mcp_server
from agentic.features import FeatureDisabled, Features

pytestmark = pytest.mark.integration


@pytest.fixture
def bridge(monkeypatch):
    state = {"calls": [], "features": Features().effective(), "provider": "offline"}

    class Handler(BaseHTTPRequestHandler):
        def respond(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            state["calls"].append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
            if self.path == "/capabilities":
                self.respond(state.get("capabilities", {"features": state["features"],
                                                         "model": {"provider": state["provider"]}}))
            else:
                self.respond([] if self.path.endswith("/events") else {"status": "completed"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append({"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body})
            self.respond({"id": "c009f6e0-dbae-4ef1-8fcb-547e806f7a96", "duplicate": False})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(mcp_server, "BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(mcp_server, "HEADERS", {"Authorization": "Bearer local-fixture-key", "X-Agent-Interface": "mcp"})
    try:
        yield state
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


async def test_bridge_enabled_tools_forward_credentials_and_server_marker(bridge):
    server = mcp_server.create_server(Features())
    assert {tool.name for tool in await server.list_tools()} == {
        "start_research_workflow", "get_workflow_status", "get_workflow_events",
    }
    await server.call_tool("start_research_workflow", {"goal": "calculate 6 * 7"})
    await server.call_tool("get_workflow_status", {"workflow_id": "fixture-id"})
    await server.call_tool("get_workflow_events", {"workflow_id": "fixture-id"})
    assert len([call for call in bridge["calls"] if call["path"] == "/capabilities"]) == 4
    post = [call for call in bridge["calls"] if call["method"] == "POST"]
    assert len(post) == 1 and post[0]["body"] == {"goal": "calculate 6 * 7"}
    assert bridge["calls"][-1]["path"] == "/workflows/fixture-id/events"
    assert all(call["headers"]["Authorization"] == "Bearer local-fixture-key" for call in bridge["calls"])
    assert all(call["headers"]["X-Agent-Interface"] == "mcp" for call in bridge["calls"])


async def test_bridge_credentials_ignore_unselected_proxy_and_ca_environment(bridge, monkeypatch, tmp_path):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "unselected-ca.pem"))
    server = mcp_server.create_server(Features())
    await server.call_tool("start_research_workflow", {"goal": "calculate 6 * 7"})
    await server.call_tool("get_workflow_status", {"workflow_id": "fixture-id"})
    await server.call_tool("get_workflow_events", {"workflow_id": "fixture-id"})
    assert len(bridge["calls"]) == 7
    assert all(call["headers"]["Authorization"] == "Bearer local-fixture-key" for call in bridge["calls"])


def test_local_mcp_disable_never_contacts_service(bridge):
    with pytest.raises(FeatureDisabled, match="mcp"):
        mcp_server.create_server(Features({"mcp": False}))
    assert bridge["calls"] == []
    bridge["features"]["mcp"] = False
    with pytest.raises(FeatureDisabled, match="mcp"):
        mcp_server.create_server(Features())
    assert [call["path"] for call in bridge["calls"]] == ["/capabilities"]


@pytest.mark.parametrize("local,remote,provider", [
    ({"dag": False}, {}, "offline"), ({}, {"dag": False}, "offline"),
    ({"model_generation": False}, {}, "openai"), ({}, {"model_generation": False}, "routed"),
])
async def test_disabled_submission_is_absent_from_mcp_tools(bridge, local, remote, provider):
    bridge["features"].update(remote)
    bridge["provider"] = provider
    server = mcp_server.create_server(Features(local))
    assert {tool.name for tool in await server.list_tools()} == {"get_workflow_status", "get_workflow_events"}


@pytest.mark.parametrize("feature,tool,args", [
    ("mcp", "get_workflow_status", {"workflow_id": "fixture-id"}),
    ("dag", "start_research_workflow", {"goal": "calculate 6 * 7"}),
    ("model_generation", "start_research_workflow", {"goal": "calculate 6 * 7"}),
])
async def test_remote_disable_after_registration_blocks_work(bridge, feature, tool, args):
    bridge["provider"] = "openai"
    server = mcp_server.create_server(Features())
    bridge["features"][feature] = False
    with pytest.raises(ToolError, match="Feature disabled: " + feature):
        await server.call_tool(tool, args)
    assert all(call["path"] == "/capabilities" for call in bridge["calls"])


@pytest.mark.parametrize("malformed", [
    [], {}, {"features": {}, "model": {"provider": "offline"}},
    {"features": {"mcp": True, "dag": True, "model_generation": 1}, "model": {"provider": "offline"}},
    {"features": Features().effective(), "model": {"provider": "private-invalid-provider"}},
])
def test_invalid_remote_capabilities_fail_closed(bridge, malformed):
    bridge["capabilities"] = malformed
    with pytest.raises(ValueError) as error:
        mcp_server.create_server(Features())
    assert "private-invalid-provider" not in str(error.value)
    assert all(call["path"] == "/capabilities" for call in bridge["calls"])


async def test_business_bridge_submits_explicit_steps_and_rechecks_feature(bridge):
    server = mcp_server.create_server(Features(), business=True)
    names = {tool.name for tool in await server.list_tools()}
    assert {"list_my_tools", "submit_tool_workflow"} <= names
    await server.call_tool("list_my_tools", {})
    assert bridge["calls"][-1]["path"] == "/mcp/bindings"
    fields = {"connection_id": "warehouse", "tool": "warehouse_stock_balance",
              "arguments": {"sku": "A", "location": "HQ"}, "idempotency_key": "operation-1"}
    await server.call_tool("submit_tool_workflow", fields)
    posted = bridge["calls"][-1]
    assert posted["path"] == "/workflows" and posted["body"]["idempotency_key"] == fields["idempotency_key"]
    assert posted["body"]["steps"] == [{"id": "execute", "tool": "mcp.call",
                                        "args": {k: fields[k] for k in ("connection_id", "tool", "arguments")}}]
    bridge["features"]["mcp_client"] = False
    with pytest.raises(ToolError, match="mcp_client"):
        await server.call_tool("submit_tool_workflow", fields)
    assert sum(row["method"] == "POST" for row in bridge["calls"]) == 1

    del bridge["features"]["mcp_client"]
    with pytest.raises(ToolError, match="mcp_client"):
        await server.call_tool("list_my_tools", {})
    older = mcp_server.create_server(Features(), business=True)
    assert "submit_tool_workflow" not in {t.name for t in await older.list_tools()}


@pytest.mark.parametrize("url", [
    "http://agent.example.test", "ftp://agent.example.test", "https://user:private@agent.example.test",
    "https://agent.example.test?key=private", "https://agent.example.test/#private",
    "http://[::ffff:127.0.0.1]:8001", "https://agent.example.test:0",
])
def test_bridge_rejects_unsuitable_destinations_before_connecting(monkeypatch, url):
    def unexpected_client(*args, **kwargs):
        pytest.fail("Invalid AGENT_URL must fail before creating an HTTP client")

    monkeypatch.setattr(mcp_server, "BASE_URL", url)
    monkeypatch.setattr(mcp_server.httpx, "Client", unexpected_client)
    with pytest.raises(ValueError, match="AGENT_URL requires HTTPS") as error:
        mcp_server.create_server(Features(), business=True)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("url", [
    "https://agent.example.test/company/api", "http://127.0.0.1:8001", "http://[::1]:8001", "http://localhost:8001",
])
def test_bridge_accepts_https_and_local_development_destinations(url):
    mcp_server._validate_api_url(url)


async def test_invalid_business_submission_reports_validation_without_echoing_its_contents(bridge):
    server = mcp_server.create_server(Features(), business=True)
    fields = {"connection_id": "company", "tool": "draft_correspondence", "idempotency_key": "draft-1",
              "arguments": {"paragraphs": ["Quarterly budget draft. " * 450]}}
    with pytest.raises(ToolError, match="Invalid tool workflow fields or argument size") as raised:
        await server.call_tool("submit_tool_workflow", fields)
    assert "Quarterly budget" not in str(raised.value)
    assert all(call["path"] == "/capabilities" for call in bridge["calls"])
