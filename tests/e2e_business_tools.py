"""Run packaged business tools through the real Agent API, worker, RAG and both stdio bridges."""
import argparse
import asyncio
import json
import sys
import time
import uuid

from agentic.business_mcp import target_config
from e2e_support import QUESTION, SOURCE, Services, require, write_report


STOCK = {"sku": "PAPER-A4", "location": "MAIN"}
PURCHASE = {"request_id": "PR-42"}
TOOLS = ("plan_stock_reorder", "warehouse_stock_balance", "warehouse_record_movement",
         "erp_create_purchase_request", "erp_purchase_request_status")


class BusinessServices(Services):
    def start(self, name, command):
        if name == "rag":
            self.reader_key = "rag-reader-" + uuid.uuid4().hex
            self.env["RAGS_KEYS_JSON"] = json.dumps({
                self.rag_key: self.tenant, self.reader_key: self.tenant, self.other_rag_key: self.tenant + "-other",
            })
            self.env["RAGS_KEY_ROLES_JSON"] = json.dumps({
                self.rag_key: ["admin"], self.reader_key: ["mcp_reader"], self.other_rag_key: ["mcp_reader"],
            })
            self.env["AGENT_RAG_KEYS_JSON"] = json.dumps({
                self.tenant: self.reader_key, self.tenant + "-other": self.other_rag_key,
            })
        if name == "api":
            self.manager_key = "manager-" + uuid.uuid4().hex
            self.env["AGENT_MCP_ADMIN_KEYS_JSON"] = json.dumps({self.manager_key: self.tenant})
            self.env["BUSINESS_KNOWLEDGE_TOKEN"] = self.reader_key
            targets = target_config(self.tenant, names=TOOLS, database=self.directory / "business.sqlite3")
            targets["knowledge"] = {
                "label": "Internal policy", "transport": "stdio", "allowed_tenants": [self.tenant],
                "command": sys.executable, "args": ["-m", "rags.mcp_server"],
                "env": {"RAGS_URL": self.rag_url, "RAGS_ENV": "test"},
                "env_refs": {"RAGS_API_KEY": "BUSINESS_KNOWLEDGE_TOKEN"},
                "tools": {"search_knowledge": {"read_only": True, "idempotent": True}},
            }
            self.env["AGENT_MCP_TARGETS_JSON"] = json.dumps(targets)
        return super().start(name, command)


def enable(fixture, connection, grants, subject):
    base = "/mcp/connections/" + connection
    definition = {"label": connection, "target_id": connection, "enabled": False,
                  "allowed_subjects": [subject], "tools": {}}
    row = fixture.request("POST", "/mcp/connections", token=fixture.manager_key, expected=201,
                          data={"id": connection, "definition": definition})
    row = fixture.request("POST", base + "/discover", token=fixture.manager_key,
                          data={"expected_revision": row["revision"]})
    discovered = {item["name"] for item in row["catalog"]["tools"]}
    require(set(grants) <= discovered and not row["definition"]["tools"], "Discovery or default-deny failed")
    if connection == "business":
        require(discovered == set(grants), "The generated target exposed tools outside the selected names")
    definition.update(enabled=True, tools={tool: {"enabled": True, "allowed_subjects": [subject]} for tool in grants})
    return fixture.request("PUT", base, token=fixture.manager_key,
                           data={"expected_revision": row["revision"], "definition": definition})


def step(step_id, tool, arguments, *, connection="business", after=None):
    return {"id": step_id, "tool": "mcp.call", "depends_on": [after] if after else [],
            "args": {"connection_id": connection, "tool": tool, "arguments": arguments}}


def get_result(state, tool):
    require(state["status"] == "completed", "Business workflow failed to complete")
    result = next(row["result"] for row in state["steps"] if row["args"]["tool"] == tool)
    require(result["provenance"]["kind"] == "external_mcp" and result["provenance"]["tool"] == tool,
            "Step did not use the managed tool dispatcher")
    return result["mcp"]


def approve(fixture, run_id):
    state = fixture.finish(run_id, statuses=("waiting_approval", "failed", "cancelled"))
    require(state["status"] == "waiting_approval", "Write did not enter independent approval")
    path = f"/workflows/{run_id}/approve/write"
    confirmation = {"approved": True, "reason": "Reviewed test document and quantity"}
    fixture.request("POST", path, data=confirmation, expected=403)
    fixture.request("POST", path, data=confirmation, token=fixture.manager_key, expected=403)
    fixture.request("POST", path, data=confirmation, token=fixture.approver)


async def bridge_order_plan(fixture, bindings):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "agentic.mcp_server", "--business"],
                                   env={"AGENT_URL": fixture.agent_url, "AGENT_API_KEY": fixture.key})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()

        async def call(name, args):
            value = await session.call_tool(name, args)
            require(not value.isError, "Inbound MCP call failed: " + name)
            return value.structuredContent or json.loads(value.content[0].text)

        require({"list_my_tools", "submit_tool_workflow", "get_workflow_status"} <=
                {tool.name for tool in (await session.list_tools()).tools}, "Business MCP bridge tools missing")
        available = await call("list_my_tools", {})
        require(available["tools"] == bindings, "MCP bridge and REST disagree on caller-visible grants")
        schema = next(row["input_schema"] for row in bindings if row["tool"] == "plan_stock_reorder")
        request = {"tool": "plan_stock_reorder", "connection_id": "business", "arguments": schema["examples"][0],
                   "idempotency_key": "business-e2e-plan"}
        first = await call("submit_tool_workflow", request)
        again = await call("submit_tool_workflow", request)
        require(first["id"] == again["id"], "Retry created a second business workflow")
        await asyncio.to_thread(fixture.finish, first["id"], timeout=40)
        state = await call("get_workflow_status", {"workflow_id": first["id"]})
        plan = get_result(state, "plan_stock_reorder")["structured_content"]
        require(plan["order_quantity"] == 8 and plan["packs"] == 2, "Returned replenishment plan was incorrect")


def run(path):
    started = time.monotonic()
    checks = []
    services = BusinessServices(step_timeout=35)
    with services as fixture:
        subject = fixture.request("GET", "/mcp/capabilities")["subject"]
        require(fixture.request("GET", "/mcp/bindings") == [], "Unconfigured requester received tool grants")
        business = enable(fixture, "business", TOOLS, subject)
        enable(fixture, "knowledge", ("search_knowledge",), subject)
        bindings = fixture.request("GET", "/mcp/bindings")
        require({row["tool"] for row in bindings} == {*TOOLS, "search_knowledge"}, "Unexpected requester catalog")
        require({row["tool"] for row in bindings if row["approval_required"]} ==
                {"warehouse_record_movement", "erp_create_purchase_request"}, "Effect policies not enforced")
        require(fixture.request("GET", "/mcp/bindings", token=fixture.other_key) == [], "Cross-tenant catalog leak")
        checks.append("Generated target, real discovery, selective grants, caller-specific catalog and effect policies")
        asyncio.run(asyncio.wait_for(bridge_order_plan(fixture, bindings), timeout=65))
        checks.append("Real MCP client lists grants, submits/retries a persisted workflow and reads the worker's reorder plan")

        receipt = step("write", "warehouse_record_movement", {**STOCK, "movement": "receipt", "quantity": 12})
        lookup = step("balance", "warehouse_stock_balance", STOCK)
        goal = "Receive and verify a delivery"
        fixture.request("POST", "/workflows", data={"goal": goal, "steps": [receipt]}, token=fixture.other_key,
                        expected=403)
        receive_run = fixture.submit(goal, steps=[receipt, {**lookup, "depends_on": ["write"]}])
        waiting = fixture.finish(receive_run, statuses=("waiting_approval", "failed"))
        require(waiting["status"] == "waiting_approval", "Stock receipt did not require approval")
        before = fixture.finish(fixture.submit("Inspect on-hand quantity", steps=[lookup]))
        require(get_result(before, "warehouse_stock_balance")["structured_content"]["quantity_on_hand"] == 0,
                "Receipt changed stock before approval")
        approve(fixture, receive_run)
        received = fixture.finish(receive_run, timeout=45)
        for tool in ("warehouse_record_movement", "warehouse_stock_balance"):
            require(get_result(received, tool)["structured_content"]["quantity_on_hand"] == 12,
                    "Receipt and persisted balance did not agree")
        fixture.request("GET", "/workflows/" + receive_run, token=fixture.other_key, expected=404)
        checks.append("Independent approval gates a real warehouse receipt; fresh subprocess reads durable stock")
        checks.append("Cross-tenant submission and result access denied; manager and requester cannot approve a write")

        purchase = step("write", "erp_create_purchase_request", {**PURCHASE, "sku": STOCK["sku"],
                                                                  "quantity": 20, "department": "Operations"})
        lookup_pr = step("lookup", "erp_purchase_request_status", PURCHASE, after="write")
        pr_run = fixture.submit("Request material and inspect purchasing status", steps=[purchase, lookup_pr])
        approve(fixture, pr_run)
        approved = fixture.finish(pr_run, timeout=45)
        purchase_status = get_result(approved, "erp_purchase_request_status")["structured_content"]
        require(purchase_status == {"found": True, **PURCHASE, "sku": STOCK["sku"], "quantity": 20,
                                     "department": "Operations", "status": "requested"}, "Unexpected purchase record")
        checks.append("Approved ERP purchase request and status read through a fresh worker-managed MCP session")

        search = step("search", "search_knowledge", {"question": QUESTION, "mode": "sparse", "top_k": 3,
                                                     "generate": False}, connection="knowledge")
        reader = fixture.request("GET", "/capabilities", token=fixture.reader_key, rag=True)
        require(set(reader["permissions"]) == {"rags:read", "rags:query", "rags:mcp"}, "Excess RAG reader rights")
        answer = fixture.finish(fixture.submit(QUESTION, steps=[search]), timeout=45)
        evidence = json.dumps(get_result(answer, "search_knowledge"), ensure_ascii=False)
        require(SOURCE in evidence and "session-policy" in evidence, "Original policy source/citation missing")
        checks.append("Managed company knowledge tool returns original text and citation with an mcp_reader key")

        fixture.request("PUT", "/mcp/connections/business", token=fixture.manager_key, data={
            "expected_revision": business["revision"], "definition": {**business["definition"], "enabled": False}})
        require([row["tool"] for row in fixture.request("GET", "/mcp/bindings")] == ["search_knowledge"],
                "Disabling business tools changed the wrong catalog")
        fixture.request("POST", "/workflows", data={"goal": goal, "steps": [receipt]}, expected=403)
        checks.append("Revocation immediately hides the business connection and denies fresh calls")
    require(services.cleaned, "Disposable services or test data survived shutdown")
    report = {"schema_version": "business-mcp-e2e-v1", "passed": True, "checks": checks,
              "storage": {"agent": "sqlite", "rag": "sqlite", "business_journal": "sqlite"},
              "model_provider": "offline", "cleanup_verified": True, "elapsed_seconds": round(time.monotonic() - started, 3)}
    write_report(path, report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default="reports/testing/business-mcp.json")
    print(json.dumps(run(parser.parse_args().report), indent=2))
