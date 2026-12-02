"""Actual PostgreSQL MCP CAS/import/audit behavior in an owned temporary schema."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic.store import MCPRevisionConflict, Store
from test_postgres_concurrency import database as database

pytestmark = [pytest.mark.integration, pytest.mark.external, pytest.mark.postgres]


def definition(label="Knowledge"):
    return {"label": label, "target_id": "fixture", "enabled": False, "allowed_subjects": [], "tools": {}}


def test_postgres_mcp_concurrent_cas_tenant_audit_and_revocation(database):
    stores = [Store(database), Store(database)]
    stores[0].mcp_put("tenant-a", "knowledge", definition(), {"tools": []}, 0, "admin", "create")

    def update(index):
        try:
            stores[index].mcp_put("tenant-a", "knowledge", definition(str(index)), {"tools": []}, 1, "admin")
            return "saved"
        except MCPRevisionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, range(2))) == ["conflict", "saved"]
    store = stores[0]
    assert store.mcp_get("tenant-a", "knowledge")["revision"] == 2
    assert store.mcp_get("tenant-b", "knowledge") is None
    assert store.mcp_list("tenant-b") == []
    events = store.mcp_events("tenant-a")
    assert [event["action"] for event in events] == ["create", "update"]
    assert [event["revision"] for event in events] == [1, 2]
    assert events[0]["id"] < events[1]["id"]
    assert store.mcp_events("tenant-a", after=events[0]["id"]) == events[1:]
    assert store.mcp_events("tenant-b") == []
    store.mcp_delete("tenant-a", "knowledge", 2, "admin")
    assert stores[1].mcp_get("tenant-a", "knowledge")["deleted"]
    assert stores[1].mcp_list("tenant-a") == []
    with pytest.raises(MCPRevisionConflict):
        stores[1].mcp_put("tenant-a", "knowledge", definition(), {"tools": []}, 0, "admin")


def test_postgres_mcp_import_rolls_back_rows_and_audit_together(database):
    store = Store(database)
    store.mcp_put("tenant-a", "existing", definition(), {"tools": []}, 0, "admin", "create")
    batch = [
        {"id": "new", "definition": definition(), "catalog": {"tools": []}, "expected_revision": 0},
        {"id": "existing", "definition": definition("Changed"), "catalog": {"tools": []}, "expected_revision": 0},
    ]
    with pytest.raises(MCPRevisionConflict):
        store.mcp_import("tenant-a", batch, "admin")
    assert store.mcp_get("tenant-a", "new") is None
    assert store.mcp_get("tenant-a", "existing")["revision"] == 1
    assert len(store.mcp_events("tenant-a")) == 1
    batch[1]["expected_revision"] = 1
    saved = store.mcp_import("tenant-a", batch, "admin")
    assert [row["revision"] for row in saved] == [1, 2]
    assert len(store.mcp_events("tenant-a")) == 3
