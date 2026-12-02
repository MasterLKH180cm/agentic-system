"""Actual RAG HTTP -> stdio MCP -> managed Agent API/worker acceptance gate.

Runs offline in disposable services using the installed sibling RAGs package.
All setup and permission changes use HTTP; no patched tools or database edits.
"""
import argparse
import json
import os
import signal
import sys
import time
import uuid

from e2e_support import QUESTION, SOURCE, Services, require, write_report


class ManagedRAGServices(Services):
    def start(self, name, command):
        if name == "rag":
            # Fixture ingestion keeps its own administrator credential. The
            # bridge and workflow service receive a separate read-only key.
            self.mcp_rag_key = "rag-mcp-" + uuid.uuid4().hex
            self.env["RAGS_KEYS_JSON"] = json.dumps({
                self.rag_key: self.tenant, self.mcp_rag_key: self.tenant,
                self.other_rag_key: self.tenant + "-other",
            })
            self.env["RAGS_KEY_ROLES_JSON"] = json.dumps({
                self.rag_key: ["admin"], self.mcp_rag_key: ["mcp_reader"],
                self.other_rag_key: ["mcp_reader"],
            })
            self.env["AGENT_RAG_KEYS_JSON"] = json.dumps({
                self.tenant: self.mcp_rag_key, self.tenant + "-other": self.other_rag_key,
            })
        if name == "api":
            # Services allocates tenant credentials/ports before it starts the
            # API. Inject the same immutable target into API and worker envs.
            self.manager_key = "mcp-manager-" + uuid.uuid4().hex
            self.env["AGENT_MCP_ADMIN_KEYS_JSON"] = json.dumps({self.manager_key: self.tenant})
            self.env["MANAGED_RAG_MCP_TOKEN"] = self.mcp_rag_key
            self.env["AGENT_MCP_TARGETS_JSON"] = json.dumps({
                "rag-knowledge": {
                    "label": "RAG knowledge for the test tenant",
                    "config_version": 1,
                    "transport": "stdio",
                    "allowed_tenants": [self.tenant],
                    "command": sys.executable,
                    "args": ["-m", "rags.mcp_server"],
                    "env": {"RAGS_URL": self.rag_url, "RAGS_ENV": "test"},
                    "env_refs": {"RAGS_API_KEY": "MANAGED_RAG_MCP_TOKEN"},
                    "tools": {
                        "search_knowledge": {"read_only": True, "idempotent": True},
                        "list_knowledge_documents": {"read_only": True, "idempotent": True},
                    },
                    "timeout_seconds": 15,
                },
            })
        return super().start(name, command)


def run(report_path: str) -> dict:
    started = time.monotonic()
    services = ManagedRAGServices(step_timeout=30)
    checks = []
    with services as fixture:
        rag_capability = fixture.request("GET", "/capabilities", rag=True, token=fixture.mcp_rag_key)
        require(set(rag_capability["permissions"]) == {"rags:read", "rags:query", "rags:mcp"},
                "Dedicated MCP credential received excess upstream permissions")
        require(rag_capability["features"]["mcp"] and not rag_capability["features"]["model_generation"],
                "MCP reader capability filtering did not preserve least privilege")
        fixture.request("POST", "/documents", rag=True, token=fixture.mcp_rag_key, expected=403,
                        data={"title": "Forbidden", "text": "MCP credentials cannot ingest sources."})
        fixture.request("POST", "/query", rag=True, token=fixture.mcp_rag_key, expected=403,
                        data={"question": QUESTION, "mode": "fusion", "generate": False})
        checks.append("Dedicated mcp_reader upstream credential has only read/query/MCP and denies writes/model generation")
        capability = fixture.request("GET", "/mcp/capabilities")
        subject = capability["subject"]
        require(capability["can_use"] and not capability["can_manage"], "Requester received management authority")
        connection = fixture.request("POST", "/mcp/connections", token=fixture.manager_key, expected=201, data={
            "id": "knowledge",
            "definition": {"label": "Knowledge", "target_id": "rag-knowledge", "enabled": False,
                           "allowed_subjects": [subject], "tools": {}},
        })
        connection = fixture.request("POST", "/mcp/connections/knowledge/discover", token=fixture.manager_key, data={
            "expected_revision": connection["revision"],
        })
        tool_names = {tool["name"] for tool in connection["catalog"]["tools"]}
        require(tool_names == {"search_knowledge", "list_knowledge_documents"},
                "Real RAG stdio discovery did not return both knowledge tools")
        require(connection["definition"]["tools"] == {}, "Discovery silently authorized tools")
        checks.append("Actual rags.mcp_server subprocess discovery via managed Agent API")
        definition = {**connection["definition"], "enabled": True, "tools": {
            "search_knowledge": {"enabled": True, "allowed_subjects": [subject], "require_approval": False},
            "list_knowledge_documents": {"enabled": True, "allowed_subjects": [subject], "require_approval": False},
        }}
        connection = fixture.request("PUT", "/mcp/connections/knowledge", token=fixture.manager_key, data={
            "expected_revision": connection["revision"], "definition": definition,
        })
        steps = [{"id": "search", "tool": "mcp.call", "args": {
            "connection_id": "knowledge", "tool": "search_knowledge",
            "arguments": {"question": QUESTION, "mode": "sparse", "top_k": 3, "generate": False},
        }}, {"id": "list", "tool": "mcp.call", "depends_on": ["search"], "args": {
            "connection_id": "knowledge", "tool": "list_knowledge_documents", "arguments": {},
        }}]
        run_id = fixture.submit(QUESTION, steps=steps)
        result = fixture.finish(run_id, timeout=35)
        require(result["status"] == "completed", "Managed RAG MCP workflow did not complete")
        outcome = result["steps"][0]["result"]
        require(outcome["provenance"]["kind"] == "external_mcp", "Result bypassed the managed MCP dispatcher")
        require(outcome["provenance"]["tool"] == "search_knowledge", "Unexpected external tool was dispatched")
        encoded = json.dumps(outcome["mcp"], ensure_ascii=False)
        require(SOURCE in encoded and "session-policy" in encoded, "Known RAG source/citation was not returned")
        require(outcome["provenance"]["revision"] == connection["revision"], "Execution lost its pinned revision")
        checks.append("Actual worker mcp.call -> RAG stdio -> authenticated RAG /query with generate:false")
        checks.append("Returned fixture text and original session-policy source preserved inside external MCP result")
        listed = result["steps"][1]["result"]
        require(listed["provenance"]["tool"] == "list_knowledge_documents", "Document listing bypassed MCP")
        require("session-policy" in json.dumps(listed["mcp"]), "MCP reader could not list the tenant source")
        checks.append("Actual list_knowledge_documents call uses the same dedicated mcp_reader credential")

        other = fixture.request("GET", "/mcp/capabilities", token=fixture.other_key)
        require(other["profiles"] == [], "Another tenant discovered the private target")
        fixture.request("GET", "/mcp/connections/knowledge", token=fixture.other_key, expected=404)
        fixture.request("POST", "/workflows", token=fixture.other_key, expected=403,
                        data={"goal": QUESTION, "steps": steps})
        fixture.request("GET", "/workflows/" + run_id, token=fixture.other_key, expected=404)
        isolated = fixture.request("POST", "/query", rag=True, token=fixture.other_rag_key, data={
            "question": QUESTION, "mode": "sparse", "top_k": 3, "generate": False,
        })
        require(not isolated["citations"], "The RAG source leaked across tenant credentials")
        checks.append("Cross-tenant target discovery, connection lookup, execution and result access denied")
        checks.append("Independent tenant-bound RAG credential cannot retrieve the fixture source")

        # Pause the actual worker before enqueueing, so revocation is guaranteed
        # to precede the next dispatch. API and worker are never restarted.
        worker_pid = fixture.worker.pid
        os.killpg(worker_pid, signal.SIGSTOP)
        try:
            queued_id = fixture.submit(QUESTION, steps=steps)
            queued = fixture.state(queued_id)
            require(queued["status"] == "queued", "Paused worker unexpectedly executed the queued step")
            revoked = fixture.request("PUT", "/mcp/connections/knowledge", token=fixture.manager_key, data={
                "expected_revision": connection["revision"],
                "definition": {**connection["definition"], "enabled": False},
            })
            require(revoked["revision"] == connection["revision"] + 1, "Revocation did not advance the revision")
        finally:
            os.killpg(worker_pid, signal.SIGCONT)
        denied = fixture.finish(queued_id, timeout=20)
        require(denied["status"] == "failed", "Queued old binding executed after hot revocation")
        require(denied["steps"][0]["result"]["outcome"] == "policy_denied", "Revocation was not a durable policy stop")
        fixture.request("POST", "/workflows", expected=403, data={"goal": QUESTION, "steps": steps})
        require(fixture.worker.pid == worker_pid and fixture.worker.poll() is None, "Revocation required a worker restart")
        checks.append("Hot disable immediately rejects new submissions and a queued pinned call on the existing worker")
        events = fixture.request("GET", "/mcp/events", token=fixture.manager_key)
        require([event["action"] for event in events] == ["create", "discover", "update", "update"],
                "Configuration audit did not preserve the expected mutations")
        require(all("definition" not in event and "catalog" not in event for event in events),
                "Configuration audit included connection contents")
        checks.append("Configuration audit records actor/action/revision without tool contents")
    require(services.cleaned, "Real service cleanup did not finish")
    report = {
        "schema_version": "managed-rag-mcp-e2e-v1", "passed": True, "checks": checks,
        "storage": {"agent": "sqlite", "rags": "sqlite"},
        "transports": ["stdio"], "model_provider": "offline",
        "upstream_rag_role": "mcp_reader",
        "real_rag_service": True, "real_agent_api": True, "real_worker": True,
        "mocked_tool_handlers": False, "cleanup_verified": True,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    write_report(report_path, report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="reports/testing/managed-rag-mcp.json")
    options = parser.parse_args()
    print(json.dumps(run(options.report), indent=2))
