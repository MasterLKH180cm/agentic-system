"""Repeat customer acceptance tasks through personal stdio or a managed Chromium dashboard."""

import argparse
import asyncio
from contextlib import ExitStack
import json
from pathlib import Path
import re
import sys
import tempfile
import time

from e2e_support import QUESTION, SOURCE, clean_environment, require, write_report


CASES = Path(__file__).with_name("fixtures") / "business_uat.json"
STOCK = {"sku": "PAPER-A4", "location": "MAIN"}


def record(report, task, **observed):
    report["checks"].append({"task": task, "observed": observed, "passed": True})


async def personal(report):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cases = json.loads(CASES.read_text(encoding="utf-8"))
    require(len(cases) == len({case["domain"] for case in cases}) == 13, "Incomplete domain acceptance matrix")
    with tempfile.TemporaryDirectory(prefix="agentic-personal-client-") as cwd:
        server = StdioServerParameters(command=sys.executable, args=["-m", "agentic.business_mcp", "serve"], cwd=cwd)
        async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as client:
            await client.initialize()
            catalog = {item.name for item in (await client.list_tools()).tools}
            require(len(catalog) == 19, "Personal installation did not return the documented stateless catalog")
            initial = await client.call_tool("calculate_invoice_totals", {"currency": "USD", "lines": []})
            require(initial.isError, "An empty invoice was accepted without correction")
            record(report, "Recover from an incomplete invoice", rejected=True)
            for case in cases:
                name = case["tool"]
                require(name in catalog, "Missing documented tool " + name)
                result = await client.call_tool(name, case["input"])
                require(not result.isError and isinstance(result.structuredContent, dict), "Failed " + name)
                observed = {key: result.structuredContent[key] for key in case["expect"]}
                require(observed == case["expect"], f"{case['role']} result differed from task expectation")
                record(report, case["task"], role=case["role"], tool=name, domain=case["domain"], result=observed)
    report["catalog_size"] = len(catalog)


def dashboard(report, executable, artifacts):
    from playwright.sync_api import expect, sync_playwright
    from e2e_browser import displayed_result, refresh, submit
    from e2e_business_tools import BusinessServices, get_result

    def identity(browser, stack, credential):
        context = browser.new_context(viewport={"width": 1200, "height": 950})
        stack.callback(context.close)
        page = context.new_page()
        page.set_default_timeout(20_000)
        page.goto(services.agent_url)
        page.get_by_label("API credential").fill(credential)
        return page

    def grants(page, connection, names, subject):
        page.get_by_role("button", name="New connection").click()
        page.locator("#mcp-id").fill(connection)
        page.locator("#mcp-label").fill(connection.title())
        page.get_by_label("Approved service").select_option(connection)
        page.get_by_label("Allowed identities for this connection").fill(subject)
        page.locator("#mcp-save").click()
        expect(page.locator("#mcp-notice")).to_contain_text("Saved.")
        page.locator("#mcp-discovery-confirm").check()
        page.locator("#mcp-discover").click()
        expect(page.locator("#mcp-notice")).to_contain_text("catalog refreshed", timeout=30_000)
        for name in names:
            card = page.locator(f'[data-tool-name="{name}"]')
            card.locator('[data-mcp-field="enabled"]').check()
            card.locator('[data-mcp-field="subjects"]').fill(subject)
            approval = card.locator('[data-mcp-field="approval"]')
            if approval.is_enabled():
                approval.uncheck()
        page.locator("#mcp-enabled").check()
        page.locator("#mcp-save").click()
        expect(page.locator("#mcp-notice")).to_contain_text("Saved.")

    def select(page, connection, tool):
        page.get_by_label("Connection / tool").select_option(label=f"{connection} / {tool}")

    def args(page, value):
        page.get_by_label("Arguments (JSON)").fill(json.dumps(value, ensure_ascii=False))

    def read(page, connection, tool, value, goal):
        select(page, connection, tool)
        args(page, value)
        run_id = submit(page, goal)
        # Wait for worker completion without changing state, then inspect through the user's screen.
        services.finish(run_id, timeout=60)
        return get_result(refresh(page, run_id, "completed"), tool)

    def screenshot(page, name):
        if artifacts:
            artifacts.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=artifacts / name, mask=[page.locator("#token")], full_page=True)
            report.setdefault("screenshots", []).append(name)

    with BusinessServices(step_timeout=45) as services, sync_playwright() as playwright, ExitStack() as stack:
        browser = playwright.chromium.launch(headless=True, executable_path=executable, env=clean_environment())
        stack.callback(browser.close)
        report["browser_version"] = browser.version
        requester = identity(browser, stack, services.key)
        requester.get_by_label("Execution").select_option(label="Call an authorized MCP tool")
        requester.get_by_role("button", name="Load my tools").click()
        expect(requester.locator("#tool-help")).to_contain_text("Ask your administrator")
        expect(requester.locator("#tool-choice option")).to_have_count(1)
        requester.get_by_role("button", name="Load MCP connections").click()
        expect(requester.locator("#mcp-identity")).to_contain_text("Subject:")
        subject = re.search(r"Subject: ([^ ]+) ·", requester.locator("#mcp-identity").inner_text())
        require(subject is not None, "New user could not identify the subject needed by the administrator")
        record(report, "New employee finds the no-grant guidance and their own identity", tools=0)

        admin = identity(browser, stack, services.manager_key)
        admin.get_by_role("button", name="Load MCP connections").click()
        expect(admin.locator("#mcp-new")).to_be_enabled()
        grants(admin, "business", ("warehouse_stock_balance", "warehouse_record_movement"), subject[1])
        grants(admin, "knowledge", ("search_knowledge",), subject[1])
        requester.get_by_role("button", name="Load my tools").click()
        expect(requester.locator("#tool-choice option")).to_have_count(4)
        record(report, "Administrator grants two stock tools and company policy search", visible_tools=3)

        select(requester, "business", "warehouse_record_movement")
        expect(requester.locator("#tool-help")).to_contain_text("independent approval")
        requester.get_by_label("Arguments (JSON)").fill("{")
        requester.get_by_role("button", name="Submit workflow").click()
        expect(requester.locator("#notice")).to_contain_text("Enter valid JSON in Arguments")
        expect(requester.get_by_label("Workflow ID", exact=True)).to_be_empty()
        args(requester, {**STOCK, "movement": "receipt", "quantity": 10})
        ticket = submit(requester, "收到十包 A4 紙，請倉庫主管核對入庫")
        services.finish(ticket, statuses=("waiting_approval", "failed"), timeout=60)
        refresh(requester, ticket, "waiting_approval")
        before = read(requester, "business", "warehouse_stock_balance", STOCK, "查核准前庫存")
        require(before["structured_content"]["quantity_on_hand"] == 0, "Stock changed before approval")
        record(report, "Clerk corrects invalid input and confirms stock is unchanged before approval",
               status="waiting_approval", on_hand=0)

        approver = identity(browser, stack, services.approver)
        state = refresh(approver, ticket, "waiting_approval")
        pending = next(row for row in state["steps"] if row["status"] == "waiting_approval")
        require(pending["args"]["arguments"] == {**STOCK, "movement": "receipt", "quantity": 10},
                "Supervisor could not verify the receipt details")
        step_id = pending["id"]
        expect(approver.locator("#approval-help")).to_contain_text("Awaiting approval: " + step_id)
        expect(approver.locator("#pending-steps option")).to_have_attribute("value", step_id)
        approver.get_by_label("Approval step ID").fill(step_id)
        screenshot(approver, "stock-approval.png")
        approver.get_by_role("button", name="Approve step").click()
        expect(approver.locator("#approve")).to_be_enabled()
        require(displayed_result(approver).get("approved") is True, "Supervisor did not receive approval confirmation")
        services.finish(ticket, timeout=60)
        receipt = get_result(refresh(requester, ticket, "completed"), "warehouse_record_movement")
        require(receipt["structured_content"]["quantity_on_hand"] == 10, "Approved receipt was incorrect")
        after = read(requester, "business", "warehouse_stock_balance", STOCK, "盤點核准後庫存")
        require(after["structured_content"]["quantity_on_hand"] == 10, "A fresh stock lookup did not agree")
        record(report, "Independent supervisor approves the verified receipt and clerk confirms a fresh balance",
               approved_step=step_id, on_hand=10)

        answer = read(requester, "knowledge", "search_knowledge",
                      {"question": QUESTION, "mode": "sparse", "top_k": 3, "generate": False},
                      "查詢公司政策依據")
        policy = answer["structured_content"] or json.loads(answer["content"][0]["text"])
        citations = policy["citations"]
        require(any(row["document_id"] == "session-policy" and SOURCE in row["text"] and row["chunk_id"]
                    for row in citations), "Policy task lacked the referenced document, chunk and original text")
        screenshot(requester, "policy-source.png")
        record(report, "Employee retrieves the internal session policy and verifies the source document",
               source="session-policy", inactivity_minutes=30)

        outsider = identity(browser, stack, services.other_key)
        outsider.get_by_label("Workflow ID", exact=True).fill(ticket)
        outsider.get_by_role("button", name="Refresh status").click()
        expect(outsider.locator("#notice")).to_have_text("Workflow not found")
        require(displayed_result(outsider) is None, "Another tenant retained a private result in the browser")
        record(report, "Employee in a second tenant cannot view the first tenant's receipt", result_visible=False)
    require(services.cleaned, "Disposable UAT data or processes survived shutdown")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", choices=("personal", "dashboard"), required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--browser-executable")
    parser.add_argument("--artifacts", type=Path, help="Optional redacted dashboard screenshots")
    args = parser.parse_args()
    started = time.monotonic()
    report = {"schema_version": "business-mock-uat-v1", "client": args.client,
              "participants": "simulated user roles", "passed": False, "checks": []}
    try:
        if args.client == "personal":
            asyncio.run(asyncio.wait_for(personal(report), timeout=120))
        else:
            dashboard(report, args.browser_executable, args.artifacts)
        report["passed"] = True
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        write_report(args.report, report)
    print(f"{args.client} mock UAT: {len(report['checks'])} checks passed")


if __name__ == "__main__":
    main()
