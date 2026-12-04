"""Warehouse and purchasing contracts with the real on-disk journal and MCP call metadata."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3

from mcp import types
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.context import RequestContext
import pytest

from agentic.business_journal import MAX_STOCK, build_tools
from agentic.mcp_management import validate_schema

pytestmark = pytest.mark.integration


def context(operation_id):
    meta = types.RequestParams.Meta(**{"agentic/operation_id": operation_id}) if operation_id is not None else None
    return Context(request_context=RequestContext(request_id=1, session=None, lifespan_context={}, meta=meta))


def tools(path, tenant="acme"):
    return {fn.__name__: fn for _, fn, _, _ in build_tools(path, tenant)}


@pytest.mark.parametrize("path,tenant", [(Path("relative.sqlite"), "acme"), (Path("/example.sqlite"), ""),
                                        (Path("/example.sqlite"), "x" * 101), (Path("/example.sqlite"), " x")])
def test_operator_binding_is_explicit(path, tenant):
    with pytest.raises(ValueError):
        build_tools(path, tenant)


def test_discovery_and_reading_an_unused_journal_leave_disk_untouched(tmp_path):
    path = tmp_path / "not created.sqlite"
    entries = build_tools(path, "acme")
    assert {fn.__name__ for _, fn, _, read_only in entries if read_only} == {
        "warehouse_stock_balance", "erp_purchase_request_status"}
    calls = tools(path)
    assert calls["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 0
    assert calls["erp_purchase_request_status"]("PR-1") == {"request_id": "PR-1", "found": False}
    assert not path.exists()
    # During another process's first transaction the file may exist before its schema does.
    path.touch()
    assert calls["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 0
    assert path.stat().st_size == 0


@pytest.mark.parametrize("operation", [None, "", "bad\nkey", " bad", "多", 4, "x" * 129])
def test_no_business_change_without_a_bounded_host_operation_id(tmp_path, operation):
    path = tmp_path / "ops.db"
    with pytest.raises(ValueError, match="managed operation ID"):
        tools(path)["warehouse_record_movement"]("A", "MAIN", "receipt", 1, context(operation))
    assert not path.exists()


def test_replay_is_stable_after_a_later_change_and_server_restart(tmp_path):
    path = tmp_path / "ops.db"
    calls = tools(path)
    receipt = calls["warehouse_record_movement"]("A", "MAIN", "receipt", 20, context("receipt-1"))
    assert receipt == {"sku": "A", "location": "MAIN", "movement": "receipt", "quantity": 20,
                       "quantity_on_hand": 20}
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    calls["warehouse_record_movement"]("A", "MAIN", "issue", 3, context("issue-1"))
    restarted = tools(path)
    assert restarted["warehouse_record_movement"]("A", "MAIN", "receipt", 20, context("receipt-1")) == receipt
    assert restarted["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 17
    with pytest.raises(ValueError, match="another journal change"):
        restarted["warehouse_record_movement"]("A", "MAIN", "receipt", 7, context("receipt-1"))
    with pytest.raises(ValueError, match="another journal change"):
        restarted["erp_create_purchase_request"]("PR-1", "A", 7, "Ops", context("receipt-1"))
    assert not restarted["erp_purchase_request_status"]("PR-1")["found"]


def test_concurrent_delivery_and_competing_issues_are_atomic(tmp_path):
    path = tmp_path / "ops.db"

    def deliver(_):
        return tools(path)["warehouse_record_movement"]("A", "MAIN", "receipt", 10, context("one-delivery"))

    def issue(index):
        try:
            return tools(path)["warehouse_record_movement"]("A", "MAIN", "issue", 6, context(str(index)))
        except ValueError as exc:
            assert str(exc) == "Insufficient stock at this location"
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(deliver, range(12)))
        issues = list(pool.map(issue, range(8)))
    assert all(result["quantity_on_hand"] == 10 for result in receipts)
    assert [result["quantity_on_hand"] for result in issues if result] == [4]
    assert tools(path)["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 4
    assert tools(path)["warehouse_stock_balance"]("A", "OTHER")["quantity_on_hand"] == 0
    assert tools(path)["warehouse_stock_balance"]("B", "MAIN")["quantity_on_hand"] == 0


def test_failed_operation_rolls_back_the_stock_and_its_replay_key(tmp_path):
    path = tmp_path / "ops.db"
    calls = tools(path)
    calls["warehouse_record_movement"]("A", "MAIN", "receipt", 5, context("initial"))
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TRIGGER reject_write BEFORE INSERT ON business_operations BEGIN "
                     "SELECT RAISE(ABORT,'test storage interruption'); END")
    with pytest.raises(ValueError, match="storage is unavailable"):
        calls["warehouse_record_movement"]("A", "MAIN", "issue", 5, context("retry"))
    assert calls["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 5
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER reject_write")
    assert calls["warehouse_record_movement"]("A", "MAIN", "issue", 5, context("retry"))["quantity_on_hand"] == 0
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE business_stock SET quantity=?", (MAX_STOCK,))
    with pytest.raises(ValueError, match="balance exceeds"):
        calls["warehouse_record_movement"]("A", "MAIN", "receipt", 1, context("too-many"))
    assert calls["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == MAX_STOCK


def test_shared_database_isolates_stock_purchases_and_operation_ids_by_tenant(tmp_path):
    path = tmp_path / "ops.db"
    a, b = tools(path, "tenant-A"), tools(path, "tenant-B")
    a["warehouse_record_movement"]("A", "MAIN", "receipt", 18, context("same"))
    a["erp_create_purchase_request"]("PR-1", "A", 13, "Alpha", context("create"))
    assert b["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 0
    assert not b["erp_purchase_request_status"]("PR-1")["found"]
    with pytest.raises(ValueError, match="missing or no longer"):
        b["erp_update_purchase_status"]("PR-1", "requested", "ordered", context("order"))
    b["warehouse_record_movement"]("A", "MAIN", "receipt", 2, context("same"))
    b["erp_create_purchase_request"]("PR-1", "B", 25, "Bravo", context("create"))
    assert a["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 18
    assert b["erp_purchase_request_status"]("PR-1")["department"] == "Bravo"
    assert a["erp_purchase_request_status"]("PR-1")["department"] == "Alpha"


@pytest.mark.parametrize("terminal", ["received", "cancelled"])
def test_purchase_status_transitions_no_stale_writes_and_stable_replay(tmp_path, terminal):
    calls = tools(tmp_path / "ops.db")
    created = calls["erp_create_purchase_request"]("PR-1", "A", 3, "Ops", context("create"))
    with pytest.raises(ValueError, match="already in use"):
        calls["erp_create_purchase_request"]("PR-1", "A", 9, "Ops", context("different-operation"))
    with pytest.raises(ValueError, match="Invalid purchase request status transition"):
        calls["erp_update_purchase_status"]("PR-1", "requested", "received", context("invalid"))
    ordered = calls["erp_update_purchase_status"]("PR-1", "requested", "ordered", context("order"))
    with pytest.raises(ValueError, match="missing or no longer"):
        calls["erp_update_purchase_status"]("PR-1", "requested", "cancelled", context("stale"))
    final = calls["erp_update_purchase_status"]("PR-1", "ordered", terminal, context("finish"))
    assert final == {"found": True, "request_id": "PR-1", "sku": "A", "department": "Ops", "quantity": 3,
                     "status": terminal}
    assert calls["erp_create_purchase_request"]("PR-1", "A", 3, "Ops", context("create")) == created
    assert calls["erp_update_purchase_status"]("PR-1", "requested", "ordered", context("order")) == ordered
    assert calls["erp_purchase_request_status"]("PR-1") == final
    assert calls["warehouse_stock_balance"]("A", "MAIN")["quantity_on_hand"] == 0


async def test_journal_mcp_inputs_exclude_host_identity_and_validate_public_bounds(tmp_path):
    path = tmp_path / "ops.db"
    server = FastMCP("journal-test")
    for _, fn, _, _ in build_tools(path, "acme"):
        server.add_tool(fn)
    for tool in await server.list_tools():
        validate_schema(tool.inputSchema)
        if tool.outputSchema is not None:
            validate_schema(tool.outputSchema)
        assert {"tenant", "path", "operation_id", "ctx"}.isdisjoint(tool.inputSchema["properties"])
    for name, args in [
        ("warehouse_stock_balance", {"sku": "", "location": "MAIN"}),
        ("warehouse_stock_balance", {"sku": "A", "location": "\t"}),
        ("warehouse_stock_balance", {"sku": "A" * 81, "location": "MAIN"}),
        ("warehouse_record_movement", {"sku": "A", "location": "MAIN", "movement": "set", "quantity": 1}),
        ("warehouse_record_movement", {"sku": "A", "location": "MAIN", "movement": "receipt", "quantity": True}),
        ("erp_create_purchase_request", {"request_id": "PR", "sku": "A", "quantity": -1, "department": "Ops"}),
        ("erp_create_purchase_request", {"request_id": "PR", "sku": "A", "quantity": 1_000_001, "department": "Ops"}),
    ]:
        with pytest.raises(ToolError, match="validation error"):
            await server.call_tool(name, args)
    assert not path.exists()
