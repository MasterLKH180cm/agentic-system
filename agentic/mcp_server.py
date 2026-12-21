"""MCP stdio bridge with local and authenticated remote feature permissions."""
import ipaddress
import os
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from agentic.config import MODEL_PROVIDERS
from agentic.features import FeatureDisabled, Features

BASE_URL = os.getenv("AGENT_URL", "http://127.0.0.1:8001").rstrip("/")
API_KEY = os.getenv("AGENT_API_KEY", "local-agent-key")
HEADERS = {"Authorization": "Bearer " + API_KEY, "X-Agent-Interface": "mcp"}


def _validate_api_url(base: str) -> None:
    """Check the configured destination before the first authenticated request."""
    try:
        url = httpx.URL(base)
        if (not url.host or url.scheme not in {"https", "http"} or url.userinfo or url.port == 0
                or len(base) > 2048 or any(ch.isspace() or not ch.isprintable() for ch in base)
                or any(ch in base for ch in ("?", "#", "\\"))):
            raise ValueError
        if url.scheme == "http" and url.host != "localhost":
            address = ipaddress.ip_address(url.host)
            if not address.is_loopback or "%" in url.host or getattr(address, "ipv4_mapped", None):
                raise ValueError
    except (ValueError, httpx.InvalidURL):
        raise ValueError("AGENT_URL requires HTTPS or loopback HTTP, without userinfo, query or fragment") from None


def remote_capabilities() -> dict:
    _validate_api_url(BASE_URL)
    with httpx.Client(timeout=20, trust_env=False) as client:
        response = client.get(BASE_URL + "/capabilities", headers=HEADERS)
        response.raise_for_status()
        result = response.json()
    if (not isinstance(result, dict) or not isinstance(result.get("features"), dict)
            or not isinstance(result.get("model"), dict)
            or not isinstance(result["model"].get("provider"), str)
            or result["model"].get("provider") not in MODEL_PROVIDERS):
        raise ValueError("Agent server returned invalid capabilities")
    # Do not interpret an older/malformed capability response as permission.
    if not {"mcp", "dag", "model_generation"} <= result["features"].keys():
        raise ValueError("Agent server returned incomplete feature permissions")
    Features(result["features"])
    return result


def permissions(local: Features, remote: dict) -> Features:
    effective = Features(local.effective(remote["features"]))
    effective.require("mcp")
    return effective


def _mount_business_tools(business, remote, effective, local, server):
    if business and remote["features"].get("mcp_client") is True and effective.enabled("mcp_client") and effective.enabled("dag"):
        def check_business():
            fresh = remote_capabilities()
            if fresh["features"].get("mcp_client") is not True:
                raise FeatureDisabled("mcp_client")
            allowed = permissions(local, fresh)
            allowed.require("mcp_client")
            allowed.require("dag")

        @server.tool()
        def list_my_tools() -> dict:
            """List your authorized connection IDs, tool names, argument schemas and approval requirements."""
            check_business()
            with httpx.Client(timeout=20, trust_env=False) as client:
                response = client.get(BASE_URL + "/mcp/bindings", headers=HEADERS)
                response.raise_for_status()
                return {"tools": response.json()}

        @server.tool()
        def submit_tool_workflow(connection_id: str, tool: str, arguments: dict, idempotency_key: str) -> dict:
            """Queue one granted tool. Reuse the same key on retries; poll get_workflow_status with the returned ID."""
            from agentic.schemas import WorkflowIn

            check_business()
            try:
                payload = WorkflowIn.model_validate({
                    "goal": "Call " + tool, "steps": [{"id": "execute", "tool": "mcp.call", "args": {
                        "connection_id": connection_id, "tool": tool, "arguments": arguments}}],
                    "idempotency_key": idempotency_key,
                })
            except ValidationError:
                # Pydantic diagnostics can include the whole business step in an MCP error.
                raise ValueError("Invalid tool workflow fields or argument size") from None
            with httpx.Client(timeout=100, trust_env=False) as client:
                response = client.post(BASE_URL + "/workflows", headers=HEADERS,
                                       json=payload.model_dump(exclude_unset=True))
                response.raise_for_status()
                return response.json()


def create_server(features: Features | None = None, *, business: bool = False):
    local = features if features is not None else Features.from_env()
    local.require("mcp")
    remote = remote_capabilities()
    effective = permissions(local, remote)
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise SystemExit("Install MCP support: uv sync --locked --extra mcp (include other selected extras)") from exc
    server = FastMCP("agentic-workflows")

    def checked(*, submitting=False):
        current = remote_capabilities()
        allowed = permissions(local, current)
        if submitting:
            allowed.require("dag")
            if current["model"]["provider"] != "offline":
                allowed.require("model_generation")

    if effective.enabled("dag") and (remote["model"]["provider"] == "offline"
                                      or effective.enabled("model_generation")):
        @server.tool()
        def start_research_workflow(goal: str) -> dict:
            """Start an allowlisted, tenant-scoped workflow; does not approve side effects."""
            checked(submitting=True)
            with httpx.Client(timeout=100, trust_env=False) as client:
                response = client.post(BASE_URL + "/workflows", headers=HEADERS, json={"goal": goal})
                response.raise_for_status()
                return response.json()

    _mount_business_tools(business, remote, effective, local, server)
    @server.tool()
    def get_workflow_status(workflow_id: str) -> dict:
        """Inspect a workflow, tool outputs, and citations."""
        checked()
        with httpx.Client(timeout=20, trust_env=False) as client:
            response = client.get(BASE_URL + "/workflows/" + quote(workflow_id, safe=""), headers=HEADERS)
            response.raise_for_status()
            return response.json()

    @server.tool()
    def get_workflow_events(workflow_id: str) -> list[dict]:
        """Inspect the append-only workflow execution events."""
        checked()
        with httpx.Client(timeout=20, trust_env=False) as client:
            response = client.get(BASE_URL + "/workflows/" + quote(workflow_id, safe="") + "/events", headers=HEADERS)
            response.raise_for_status()
            return response.json()

    return server


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--business", action="store_true", help="Expose the caller's granted MCP tools as workflows")
    create_server(business=parser.parse_args().business).run(transport="stdio")
