"""Operator-owned warehouse and purchasing journal for a tenant-bound stdio server."""
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from mcp.server.fastmcp import Context
from pydantic import AfterValidator, Field


def _identifier(value: str) -> str:
    if value != value.strip() or not value.isprintable():
        raise ValueError("Use a printable identifier without surrounding whitespace")
    return value


Identifier = Annotated[str, Field(min_length=1, max_length=80, strict=True), AfterValidator(_identifier)]
Quantity = Annotated[int, Field(ge=1, le=1_000_000, strict=True)]
Movement = Literal["receipt", "issue"]
OpenStatus = Literal["requested", "ordered"]
NextStatus = Literal["ordered", "received", "cancelled"]
MAX_STOCK = 1_000_000_000_000

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS business_stock (tenant TEXT NOT NULL, sku TEXT NOT NULL, "
    "location TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity >= 0), PRIMARY KEY(tenant, sku, location))",
    "CREATE TABLE IF NOT EXISTS business_purchase (tenant TEXT NOT NULL, request_id TEXT NOT NULL, "
    "sku TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity > 0), department TEXT NOT NULL, "
    "status TEXT NOT NULL CHECK(status IN ('requested','ordered','received','cancelled')), PRIMARY KEY(tenant, request_id))",
    "CREATE TABLE IF NOT EXISTS business_operations (tenant TEXT NOT NULL, operation_id TEXT NOT NULL, "
    "fingerprint TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(tenant, operation_id))",
)


def _operation_id(ctx: Context) -> str:
    meta = ctx.request_context.meta
    value = (meta.model_extra or {}).get("agentic/operation_id") if meta else None
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or not value.isascii() or not value.isprintable() or value != value.strip():
        raise ValueError("A managed operation ID is required for journal changes")
    return value


@contextmanager
def _database(path: Path, *, write: bool) -> Iterator[sqlite3.Connection | None]:
    try:
        if write:
            # SQLite otherwise creates databases according to the ambient umask.
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        elif not path.exists():
            yield None
            return
        uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write:
                for statement in _SCHEMA:
                    conn.execute(statement)
            elif not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='business_operations'").fetchone():
                # Another process may be creating this journal for the first time.
                yield None
                return
            yield conn
            conn.commit()
    except (sqlite3.Error, OSError):
        raise ValueError("Business journal storage is unavailable") from None


def _mutate(path: Path, tenant: str, ctx: Context, tool: str, payload: dict,
            apply: Callable[[sqlite3.Connection], dict]) -> dict:
    operation = _operation_id(ctx)
    encoded = json.dumps([tool, payload], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    with _database(path, write=True) as conn:
        previous = conn.execute("SELECT fingerprint, result FROM business_operations WHERE tenant=? AND operation_id=?",
                                (tenant, operation)).fetchone()
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise ValueError("Operation ID already belongs to another journal change")
            return json.loads(previous["result"])
        result = apply(conn)
        conn.execute("INSERT INTO business_operations (tenant, operation_id, fingerprint, result) VALUES (?, ?, ?, ?)",
                     (tenant, operation, fingerprint, json.dumps(result)))
        return result


def _balance(conn: sqlite3.Connection | None, tenant: str, sku: str, location: str) -> int:
    if conn is None:
        return 0
    row = conn.execute("SELECT quantity FROM business_stock WHERE tenant=? AND sku=? AND location=?",
                       (tenant, sku, location)).fetchone()
    return row["quantity"] if row else 0


def _purchase(conn: sqlite3.Connection | None, tenant: str, request_id: str) -> dict:
    row = None if conn is None else conn.execute(
        "SELECT request_id, sku, quantity, department, status FROM business_purchase WHERE tenant=? AND request_id=?",
        (tenant, request_id)).fetchone()
    if row is None:
        return {"found": False, "request_id": request_id}
    return {"found": True, **dict(row)}


def _stock_tools(tenant, database):
    def warehouse_record_movement(sku: Identifier, location: Identifier, movement: Movement,
                                  quantity: Quantity, ctx: Context) -> dict:
        """Record a receipt or issue of whole units at one stock location and return its resulting balance."""
        event = {"sku": sku, "location": location, "movement": movement, "quantity": quantity}

        def apply(conn):
            balance = _balance(conn, tenant, sku, location)
            balance += quantity if movement == "receipt" else -quantity
            if balance < 0:
                raise ValueError("Insufficient stock at this location")
            if balance > MAX_STOCK:
                raise ValueError("Location balance exceeds the journal limit")
            conn.execute("INSERT INTO business_stock (tenant, sku, location, quantity) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT(tenant, sku, location) DO UPDATE SET quantity=excluded.quantity",
                         (tenant, sku, location, balance))
            return {**event, "quantity_on_hand": balance}

        return _mutate(database, tenant, ctx, "warehouse_record_movement", event, apply)

    def warehouse_stock_balance(sku: Identifier, location: Identifier) -> dict:
        """Look up whole units on hand for a single SKU and stock location in the local journal."""
        with _database(database, write=False) as conn:
            return {"sku": sku, "location": location, "quantity_on_hand": _balance(conn, tenant, sku, location)}
    return warehouse_record_movement, warehouse_stock_balance


def _purchase_tools(tenant, database):
    def erp_create_purchase_request(request_id: Identifier, sku: Identifier, quantity: Quantity,
                                    department: Identifier, ctx: Context) -> dict:
        """Create a local purchase request for whole units, using the department's unique request ID."""
        details = {"request_id": request_id, "sku": sku, "quantity": quantity, "department": department}

        def apply(conn):
            if _purchase(conn, tenant, request_id)["found"]:
                raise ValueError("Purchase request ID is already in use")
            conn.execute("INSERT INTO business_purchase (tenant, request_id, sku, quantity, department, status) "
                         "VALUES (?, ?, ?, ?, ?, 'requested')", (tenant, request_id, sku, quantity, department))
            return {"found": True, **details, "status": "requested"}

        return _mutate(database, tenant, ctx, "erp_create_purchase_request", details, apply)

    def erp_purchase_request_status(request_id: Identifier) -> dict:
        """Look up a local purchase request's department, item, whole-unit quantity and current status."""
        with _database(database, write=False) as conn:
            return _purchase(conn, tenant, request_id)

    def erp_update_purchase_status(request_id: Identifier, expected_status: OpenStatus,
                                   new_status: NextStatus, ctx: Context) -> dict:
        """Track local purchasing progress: requested to ordered/cancelled, or ordered to received/cancelled. Stock is recorded separately."""
        change = {"request_id": request_id, "expected_status": expected_status, "new_status": new_status}

        def apply(conn):
            allowed = {"requested": {"ordered", "cancelled"}, "ordered": {"received", "cancelled"}}
            if new_status not in allowed[expected_status]:
                raise ValueError("Invalid purchase request status transition")
            updated = conn.execute("UPDATE business_purchase SET status=? WHERE tenant=? AND request_id=? AND status=?",
                                   (new_status, tenant, request_id, expected_status))
            if updated.rowcount != 1:
                raise ValueError("Purchase request missing or no longer in the expected status")
            return _purchase(conn, tenant, request_id)

        return _mutate(database, tenant, ctx, "erp_update_purchase_status", change, apply)
    return erp_create_purchase_request, erp_purchase_request_status, erp_update_purchase_status


def build_tools(database: Path, tenant: str) -> tuple:
    """Bind tools to trusted startup values. Discovery requires no database access."""
    if not database.is_absolute():
        raise ValueError("Set an absolute journal database path")
    if not isinstance(tenant, str) or not 1 <= len(tenant) <= 100:
        raise ValueError("Set an explicit journal tenant")
    _identifier(tenant)

    warehouse_record_movement, warehouse_stock_balance = _stock_tools(tenant, database)
    erp_create_purchase_request, erp_purchase_request_status, erp_update_purchase_status = _purchase_tools(tenant, database)
    stock = {"sku": "PAPER-A4", "location": "MAIN"}
    purchase = {"request_id": "PR-1042"}
    return (
        ("warehouse", warehouse_record_movement, {**stock, "movement": "receipt", "quantity": 10}, False),
        ("warehouse", warehouse_stock_balance, stock, True),
        ("erp", erp_create_purchase_request, {**purchase, "sku": "PAPER-A4", "quantity": 10, "department": "Office"}, False),
        ("erp", erp_purchase_request_status, purchase, True),
        ("erp", erp_update_purchase_status, {**purchase, "expected_status": "requested", "new_status": "ordered"}, False),
    )
