"""Durable MCP revisions, transactional imports, and tenant isolation."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic.store import MCPRevisionConflict, Store

pytestmark = pytest.mark.integration


def definition(label="Fixture"):
    return {"label": label, "target_id": "fixture", "enabled": False, "allowed_subjects": [], "tools": {}}


def test_revisions_are_shared_across_instances_and_deleted_ids_cannot_be_rebound(tmp_path):
    path = str(tmp_path / "shared.db")
    first, second = Store(path), Store(path)
    original = first.mcp_put("a", "knowledge", definition(), {"tools": []}, 0, "admin")
    assert original["revision"] == 1
    assert second.mcp_get("a", "knowledge") == original
    assert second.mcp_get("b", "knowledge") is None
    assert second.mcp_list("b") == []
    updated = second.mcp_put("a", "knowledge", definition("Updated"), {"tools": []}, 1, "admin")
    assert updated["revision"] == 2
    assert first.mcp_list("a") == [updated]
    with pytest.raises(MCPRevisionConflict):
        first.mcp_put("a", "knowledge", definition(), {"tools": []}, 1, "admin")
    deleted = first.mcp_delete("a", "knowledge", 2, "admin")
    assert deleted == {"id": "knowledge", "revision": 3, "deleted": True}
    assert second.mcp_list("a") == []
    assert second.mcp_get("a", "knowledge")["deleted"]
    with pytest.raises(MCPRevisionConflict):
        second.mcp_put("a", "knowledge", definition(), {"tools": []}, 0, "admin")
    # The same spelling in another tenant is a separate namespace.
    assert second.mcp_put("b", "knowledge", definition(), {"tools": []}, 0, "admin-b")["revision"] == 1
    events = first.mcp_events("a")
    assert [event["revision"] for event in events] == [1, 2, 3]
    assert [event["action"] for event in events] == ["update", "update", "delete"]
    assert all(set(event) == {"id", "connection_id", "revision", "actor", "action", "timestamp"} for event in events)
    assert first.mcp_events("a", after=events[1]["id"]) == events[2:]


def test_stale_import_rolls_back_all_rows_and_audit_records(tmp_path):
    store = Store(str(tmp_path / "import.db"))
    store.mcp_put("a", "existing", definition(), {"tools": []}, 0, "admin")
    with pytest.raises(MCPRevisionConflict):
        store.mcp_import("a", [
            {"id": "new", "expected_revision": 0, "definition": definition(), "catalog": {"tools": []}},
            {"id": "existing", "expected_revision": 0, "definition": definition(), "catalog": {"tools": []}},
        ], "admin")
    assert store.mcp_get("a", "new") is None
    assert store.mcp_get("a", "existing")["revision"] == 1
    assert len(store.mcp_events("a")) == 1
    rows = store.mcp_import("a", [
        {"id": "new", "expected_revision": 0, "definition": definition(), "catalog": {"tools": []}},
        {"id": "existing", "expected_revision": 1, "definition": definition(), "catalog": {"tools": []}},
    ], "admin")
    assert [row["revision"] for row in rows] == [1, 2]


def test_two_writers_cannot_apply_the_same_expected_revision(tmp_path):
    path = str(tmp_path / "race.db")
    stores = [Store(path), Store(path)]
    stores[0].mcp_put("a", "knowledge", definition(), {"tools": []}, 0, "admin")

    def update(index):
        try:
            stores[index].mcp_put("a", "knowledge", definition(str(index)), {"tools": []}, 1, "admin")
            return "saved"
        except MCPRevisionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, range(2)))
    assert sorted(results) == ["conflict", "saved"]
    assert stores[0].mcp_get("a", "knowledge")["revision"] == 2
    assert len(stores[0].mcp_events("a")) == 2


def test_connection_limit_and_invalid_data_do_not_leave_partial_rows(tmp_path):
    store = Store(str(tmp_path / "limits.db"))
    for number in range(32):
        store.mcp_put("a", f"connection-{number}", definition(), {"tools": []}, 0, "admin")
    with pytest.raises(ValueError, match="limit"):
        store.mcp_put("a", "overflow", definition(), {"tools": []}, 0, "admin")
    with pytest.raises(ValueError):
        store.mcp_put("b", "bad", definition(), {"private": float("nan")}, 0, "admin")
    assert store.mcp_list("b") == []
    assert store.mcp_events("b") == []
    store.mcp_delete("a", "connection-0", 1, "admin")
    assert store.mcp_put("a", "replacement", definition(), {"tools": []}, 0, "admin")["revision"] == 1
