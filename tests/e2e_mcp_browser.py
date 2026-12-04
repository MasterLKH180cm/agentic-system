"""Real browser/API/worker/stdio-MCP management and live-revocation gate.

Uses disposable tenant credentials, two real HTTP services, an independent
worker and an operator-bound MCP subprocess. No production path is monkeypatched.
"""
import argparse
import json
import os
import signal
import sys
import time
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path

from e2e_support import ROOT, Services, clean_environment, require, write_report

EXPECTED = ["management_separation", "approved_target_create", "real_stdio_discovery",
            "operator_policy_ceiling", "real_tool_execution", "revision_conflict",
            "live_revocation", "discovery_revokes_grants", "config_round_trip",
            "atomic_import_conflict", "audit_pagination", "tenant_and_stale_response_isolation",
            "durable_delete", "credential_lifetime"]


class MCPServices(Services):
    def start(self, name, command):
        if name == "api":
            self.mcp_admin = "mcp-admin-" + uuid.uuid4().hex
            self.journal = self.directory / "mcp-calls.jsonl"
            self.env["AGENT_MCP_ADMIN_KEYS_JSON"] = json.dumps({self.mcp_admin: self.tenant})
            self.env["AGENT_MCP_TARGETS_JSON"] = json.dumps({"browser-fixture": {
                "label": "Browser fixture service", "transport": "stdio",
                "command": sys.executable,
                "args": [str(ROOT / "tests" / "mcp_browser_fixture.py")],
                "allowed_tenants": [self.tenant],
                "env": {"FIXTURE_JOURNAL": str(self.journal)},
                "timeout_seconds": 8.0,
                "tools": {
                    "echo_text": {"read_only": True, "idempotent": True},
                    "save_note": {"read_only": False, "idempotent": True},
                    "unsafe_note": {"read_only": False, "idempotent": False},
                },
            }})
        return super().start(name, command)

    def mcp(self, method, path, *, data=None, expected=200):
        return self.request(method, path, data=data, token=self.mcp_admin, expected=expected)

    def calls(self):
        return [json.loads(line) for line in self.journal.read_text().splitlines()] if self.journal.exists() else []


def shot(page, directory, report, name):
    path = directory / name
    page.screenshot(path=str(path), full_page=True)
    report["screenshots"].append(str(path))


def check(report, name, **details):
    report["checks"].append({"id": name, "passed": True, **details})


def run(page, services, report, artifacts):
    from playwright.sync_api import expect

    credentials = [services.key, services.other_key, services.approver, services.mcp_admin]
    transport = {"credential_leak": False, "missing_auth": False, "mcp_requests": 0}

    def inspect(request):
        transport["credential_leak"] |= any(key in request.url or key in (request.post_data or "")
                                             for key in credentials)
        if "/mcp/" in request.url:
            transport["mcp_requests"] += 1
            transport["missing_auth"] |= not request.headers.get("authorization", "").startswith("Bearer ")

    page.on("request", inspect)
    response = page.goto(services.agent_url)
    csp = response.headers.get("content-security-policy", "")
    require("script-src 'sha256-" in csp and "connect-src 'self'" in csp,
            "Management UI weakened the dashboard CSP")
    page.locator("#token").fill(services.key)
    page.locator("#mcp-load").click()
    expect(page.locator("#mcp-identity")).to_contain_text("Read access")
    expect(page.locator("#mcp-new")).to_be_disabled()
    subject = services.request("GET", "/mcp/capabilities")["subject"]
    denied = services.request("POST", "/mcp/connections", expected=403, data={
        "id": "not-authorized", "definition": {"label": "Denied", "target_id": "browser-fixture"},
    })
    require(denied.get("detail") == "Permission denied", "Requester management rejection was not authoritative")
    services.mcp("POST", "/workflows", expected=403, data={"goal": "Calculate 6 * 7"})
    check(report, EXPECTED[0], requester_cannot_manage=True, administrator_cannot_execute=True)

    page.locator("#token").fill(services.mcp_admin)
    page.locator("#mcp-load").click()
    expect(page.locator("#mcp-new")).to_be_enabled()
    page.locator("#mcp-new").click()
    page.locator("#mcp-id").fill("browser-connection")
    page.locator("#mcp-label").fill("Browser knowledge tools")
    page.locator("#mcp-target").select_option("browser-fixture")
    page.locator("#mcp-subjects").fill(subject)
    expect(page.locator("#mcp-enabled")).not_to_be_checked()
    page.locator("#mcp-save").click()
    expect(page.locator("#mcp-notice")).to_contain_text("Saved.")
    path = "/mcp/connections/browser-connection"
    current = services.mcp("GET", path)
    require(current["revision"] == 1 and not current["definition"]["enabled"],
            "UI did not create a disabled first revision")
    require(not services.calls(), "Creating a connection invoked a remote tool")
    check(report, EXPECTED[1], default_enabled=False, revision=1)

    page.locator("#mcp-discovery-confirm").check()
    page.locator("#mcp-discover").click()
    expect(page.locator("#mcp-notice")).to_contain_text("catalog refreshed")
    echo = page.locator('[data-tool-name="echo_text"]')
    effect = page.locator('[data-tool-name="save_note"]')
    unsafe = page.locator('[data-tool-name="unsafe_note"]')
    expect(echo).to_be_visible()
    expect(echo).to_contain_text("<img src=x onerror=window.fixtureXss=true>")
    require(page.locator("#mcp-tools img").count() == 0 and not page.evaluate("() => Boolean(window.fixtureXss)"),
            "Remote tool description became executable browser content")
    require(not services.calls(), "Discovery invoked a remote tool")
    check(report, EXPECTED[2], protocol="stdio", remote_tools=3, discovery_calls_no_tool=True)

    expect(effect).to_contain_text("Effect: approval required")
    expect(effect.locator('[data-mcp-field="approval"]')).to_be_checked()
    expect(effect.locator('[data-mcp-field="approval"]')).to_be_disabled()
    expect(unsafe.locator('[data-mcp-field="enabled"]')).to_be_disabled()
    expect(unsafe).to_contain_text("non-idempotent")
    echo.locator('[data-mcp-field="enabled"]').check()
    echo.locator('[data-mcp-field="subjects"]').fill(subject)
    echo.locator('[data-mcp-field="approval"]').uncheck()
    page.locator("#mcp-enabled").check()
    page.locator("#mcp-save").click()
    expect(page.locator("#mcp-notice")).to_contain_text("Saved.")
    current = services.mcp("GET", path)
    require(current["definition"]["tools"]["echo_text"]["allowed_subjects"] == [subject],
            "UI did not persist the exact invocation identity")
    check(report, EXPECTED[3], untrusted_hints_cannot_remove_approval=True, non_idempotent_disabled=True)
    shot(page, artifacts, report, "managed-tool-grants.png")

    def invoke(message):
        return services.submit("Use managed MCP fixture", steps=[{
            "id": "external", "tool": "mcp.call", "args": {
                "connection_id": "browser-connection", "tool": "echo_text", "arguments": {"message": message},
            },
        }])

    # Run with a requester identity through the same dashboard that loaded grants.
    page.locator("#token").fill(services.key)
    page.locator("#mode").select_option("mcp")
    page.locator("#tool-load").click()
    expect(page.locator("#tool-choice option")).to_have_count(2)
    page.locator("#tool-choice").select_option(label="browser-connection / echo_text")
    page.locator("#tool-args").fill('{"message":"Browser MCP execution"}')
    committed = []
    def lose_reply(route):
        reply = route.fetch()
        require(reply.status == 202, "Workflow did not commit")
        committed.append(reply.json()["id"])
        route.abort("connectionreset")

    page.route(services.agent_url + "/workflows", lose_reply, times=1)
    page.locator("#submit").click()
    expect(page.locator("#notice")).to_contain_text("Submission is unconfirmed")
    page.locator("#tool-load").click()
    expect(page.locator("#tool-load")).to_be_enabled()
    expect(page.locator("#tool-args")).to_have_value('{"message":"Browser MCP execution"}')
    page.locator("#submit").click()
    expect(page.locator("#run")).not_to_have_value("")
    run_id = page.locator("#run").input_value()
    require(committed == [run_id], "Catalog refresh lost the pending submission identity")
    page.locator("#token").fill(services.mcp_admin)
    expect(page.locator("#tool-choice option")).to_have_count(1)
    expect(page.locator("#tool-args")).to_have_value("{}")
    page.locator("#mcp-load").click()
    page.locator("#mcp-selection").select_option("browser-connection")
    expect(page.locator("#mcp-label")).to_have_value(current["definition"]["label"])
    state = services.finish(run_id)
    require(state["status"] == "completed" and "Browser MCP execution" in json.dumps(state["steps"]),
            "Managed MCP workflow did not execute the real external tool")
    require(services.calls() == [{"tool": "echo_text"}], "Actual tool invocation journal is incorrect")
    check(report, EXPECTED[4], independent_worker=True, real_calls=1)

    external = {**current["definition"], "label": "Changed by another administrator"}
    updated = services.mcp("PUT", path, data={"expected_revision": current["revision"], "definition": external})
    page.locator("#mcp-label").fill("Stale browser edit")
    page.locator("#mcp-save").click()
    expect(page.locator("#mcp-notice")).to_contain_text("revision changed")
    require(services.mcp("GET", path)["definition"]["label"] == external["label"],
            "Stale browser save overwrote newer configuration")
    page.locator("#mcp-reload").click()
    expect(page.locator("#mcp-revision")).to_contain_text("Saved revision " + str(updated["revision"]))
    check(report, EXPECTED[5], status=409, newer_edit_preserved=True)

    worker_pid = services.worker.pid
    os.kill(worker_pid, signal.SIGSTOP)
    try:
        revoked = invoke("Must never reach remote MCP")
        page.locator("#mcp-disable").click()
        expect(page.locator("#mcp-notice")).to_contain_text("Connection disabled")
    finally:
        os.kill(worker_pid, signal.SIGCONT)
    state = services.finish(revoked)
    require(state["status"] == "failed" and len(services.calls()) == 1,
            "Hot revocation allowed a queued tool call to reach the remote service")
    require(services.worker.pid == worker_pid and services.worker.poll() is None,
            "Revocation required a worker restart")
    check(report, EXPECTED[6], same_worker_process=True, queued_call_blocked=True)

    page.locator("#mcp-enabled").check()
    page.locator("#mcp-save").click()
    expect(page.locator("#mcp-notice")).to_contain_text("Saved.")
    page.locator("#mcp-discovery-confirm").check()
    page.locator("#mcp-discover").click()
    expect(page.locator("#mcp-notice")).to_contain_text("All tool grants were removed")
    expect(echo.locator('[data-mcp-field="enabled"]')).not_to_be_checked()
    current = services.mcp("GET", path)
    require(current["definition"]["tools"] == {}, "Discovery retained pre-review tool grants")
    require(len(services.calls()) == 1, "Refresh invoked a tool")
    check(report, EXPECTED[7], grants_cleared=True)

    page.locator("#mcp-config summary").click()
    with page.expect_download() as download:
        page.locator("#mcp-export").click()
    exported = json.loads(Path(download.value.path()).read_text())
    require(exported["connections"][0]["expected_revision"] == current["revision"],
            "Export omitted optimistic concurrency information")
    require(not any(key in json.dumps(exported) for key in credentials), "Export included credentials")
    exported["connections"][0]["definition"]["label"] = "Imported browser connection"
    page.locator("#mcp-import-json").fill(json.dumps(exported))
    page.locator("#mcp-import").click()
    expect(page.locator("#mcp-notice")).to_contain_text("imported atomically")
    current = services.mcp("GET", path)
    require(current["definition"]["label"] == "Imported browser connection", "UI import did not persist")
    check(report, EXPECTED[8], exported_secrets=False, import_committed=True)

    conflict = {"connections": [
        {"id": current["id"], "expected_revision": current["revision"],
         "definition": {**current["definition"], "label": "Must roll back"}},
        {"id": "missing-import-target", "expected_revision": 1,
         "definition": {"label": "Must not exist", "target_id": "browser-fixture"}},
    ]}
    page.locator("#mcp-import-json").fill(json.dumps(conflict))
    page.locator("#mcp-import").click()
    expect(page.locator("#mcp-notice")).to_contain_text("revision changed")
    require(services.mcp("GET", path)["revision"] == current["revision"],
            "Failed atomic import changed an earlier entry")
    require(len(services.mcp("GET", "/mcp/connections")) == 1, "Failed import created a partial connection")
    page.locator("#mcp-history").click()
    expect(page.locator("#mcp-audit")).to_contain_text("discover")
    check(report, EXPECTED[9], earlier_update_rolled_back=True)

    # Generate genuine audit events through authorized mutations, not direct
    # database writes, to exercise the server's existing after/limit contract.
    for index in range(105):
        current = services.mcp("PUT", path, data={
            "expected_revision": current["revision"],
            "definition": {**current["definition"], "label": "Audit pagination " + str(index)},
        })
    page.locator("#mcp-history").click()
    expect(page.locator("#mcp-history-status")).to_contain_text("Showing events 1–100")
    first_page = json.loads(page.locator("#mcp-audit").inner_text())
    require(len(first_page) == 100, "History did not load the first bounded page")
    expect(page.locator("#mcp-history-next")).to_be_enabled()
    with page.expect_request(lambda request: request.url == services.agent_url +
                             "/mcp/events?after=" + str(first_page[-1]["id"]) + "&limit=100"):
        page.locator("#mcp-history-next").click()
    expect(page.locator("#mcp-history-status")).to_contain_text("Showing events 101–")
    second_page = json.loads(page.locator("#mcp-audit").inner_text())
    require(0 < len(second_page) < 100 and all(event["id"] > first_page[-1]["id"] for event in second_page),
            "History pagination repeated or skipped the cursor contract")
    expect(page.locator("#mcp-history-next")).to_be_disabled()
    expect(page.locator("#mcp-history-status")).to_contain_text("Reached the current end")
    page.locator("#mcp-history").click()
    expect(page.locator("#mcp-history-status")).to_contain_text("Showing events 1–100")
    require(json.loads(page.locator("#mcp-audit").inner_text()) == first_page,
            "Reload history did not reset the cursor to the first page")
    check(report, EXPECTED[10], page_size=100, later_events=len(second_page), reload_resets_cursor=True)

    # Delay a genuine response at the browser transport, then change identity.
    delayed = []
    url = services.agent_url + "/mcp/connections"
    page.route(url, lambda route: delayed.append((route, route.fetch())), times=1)
    page.locator("#mcp-reload").click()
    deadline = time.monotonic() + 10
    while not delayed and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    require(delayed, "A real management response was not buffered")
    page.locator("#token").fill(services.other_key)
    expect(page.locator("#mcp-content")).to_be_hidden()
    expect(page.locator("#mcp-import-json")).to_have_value("")
    expect(page.locator("#mcp-audit")).to_have_text("")
    expect(page.locator("#mcp-history-status")).to_have_text("History not loaded.")
    expect(page.locator("#mcp-history-next")).to_be_disabled()
    page.locator("#mcp-load").click()
    expect(page.locator("#mcp-identity")).to_contain_text(services.tenant + "-other")
    with page.expect_response(lambda result: result.url == url and
                              result.request.headers.get("authorization") == "Bearer " + services.mcp_admin) as response:
        delayed[0][0].fulfill(response=delayed[0][1])
    response.value.body()
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    require(page.locator('#mcp-selection option[value="browser-connection"]').count() == 0,
            "A stale management response exposed another tenant's connection")
    services.request("GET", path, token=services.other_key, expected=404)
    check(report, EXPECTED[11], late_response_ignored=True, other_tenant_status=404)

    page.locator("#token").fill(services.mcp_admin)
    page.locator("#mcp-load").click()
    expect(page.locator('#mcp-selection option[value="browser-connection"]')).to_have_count(1)
    expect(page.locator("#mcp-history-next")).to_be_disabled()
    with page.expect_request(lambda request: request.url == services.agent_url + "/mcp/events?after=0&limit=100"):
        page.locator("#mcp-history").click()
    expect(page.locator("#mcp-history-status")).to_contain_text("Showing events 1–100")
    page.locator("#mcp-selection").select_option("browser-connection")
    page.locator("#mcp-delete-confirm").fill("browser-connection")
    page.locator("#mcp-delete").click()
    expect(page.locator("#mcp-notice")).to_contain_text("Connection deleted")
    services.mcp("GET", path, expected=404)
    services.mcp("POST", "/mcp/connections", expected=409, data={
        "id": "browser-connection", "definition": {"label": "Reused ID", "target_id": "browser-fixture"},
    })
    require(len(services.calls()) == 1, "Connection lifecycle unexpectedly invoked another tool")
    check(report, EXPECTED[12], tombstone_retained=True)

    require(transport["mcp_requests"] > 15 and not transport["credential_leak"] and not transport["missing_auth"],
            "Management browser requests leaked credentials or omitted authentication")
    require(page.evaluate("() => ({local: {...localStorage}, session: {...sessionStorage}})") ==
            {"local": {}, "session": {}}, "Management data persisted in browser storage")
    require(not page.context.cookies(), "Management credentials persisted in cookies")
    page.reload()
    expect(page.locator("#token")).to_have_value("")
    expect(page.locator("#mcp-content")).to_be_hidden()
    expect(page.locator("#mcp-import-json")).to_have_value("")
    check(report, EXPECTED[13], authorization_header_only=True, page_memory_only=True)
    shot(page, artifacts, report, "management-after-reload.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--browser-executable")
    args = parser.parse_args()
    started = time.perf_counter()
    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    services = MCPServices(step_timeout=45, postgres=os.getenv("AGENT_E2E_POSTGRES_URL"),
                           rag_postgres=os.getenv("RAGS_E2E_POSTGRES_URL"))
    browser = None
    report = {"schema_version": "agent-mcp-browser-e2e-v1", "status": "failed",
              "expected_checks": EXPECTED, "checks": [], "page_errors": [], "screenshots": [],
              "real_services": ["rag-http", "agent-http", "independent-worker", "stdio-mcp", "chromium"],
              "backend": "postgresql" if services.postgres else "sqlite", "live_paid_provider": False}
    try:
        from playwright.sync_api import sync_playwright
        with services, sync_playwright() as playwright, ExitStack() as cleanup:
            browser = playwright.chromium.launch(headless=True, executable_path=args.browser_executable,
                                                  env=clean_environment())
            cleanup.callback(browser.close)
            report["browser_version"] = browser.version
            context = browser.new_context(viewport={"width": 1100, "height": 950})
            cleanup.callback(context.close)
            page = context.new_page()
            page.set_default_timeout(15_000)
            page.on("pageerror", lambda error: report["page_errors"].append(str(error)[:1000]))
            try:
                run(page, services, report, artifacts)
                require(not report["page_errors"], "Management UI raised an uncaught JavaScript error")
            except BaseException:
                with suppress(Exception):
                    shot(page, artifacts, report, "failure.png")
                    report["browser_failure"] = {"notice": page.locator("#mcp-notice").inner_text()[:1000]}
                raise
        require([item["id"] for item in report["checks"]] == EXPECTED, "A management browser check did not execute")
        report["status"] = "passed"
    except BaseException as error:
        report["error"] = {"type": type(error).__name__, "message": str(error)[:1000]}
        report["service_diagnostics"] = services.diagnostics
        raise
    finally:
        report["browser_closed"] = browser is None or not browser.is_connected()
        report["cleanup_completed"] = services.cleaned and report["browser_closed"]
        report["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        write_report(args.report, report)
        print(json.dumps({"status": report["status"], "completed_checks": len(report["checks"]),
                          "expected_checks": len(EXPECTED), "report": args.report}, indent=2))


if __name__ == "__main__":
    main()
