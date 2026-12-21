"""DDL and journal initialization for the durable workflow store."""
import sqlite3
from time import monotonic, sleep


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, goal TEXT NOT NULL,
 status TEXT NOT NULL, idempotency_key TEXT, request_hash TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 specification TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS runs_idempotency
 ON runs(tenant,idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS runs_tenant ON runs(tenant,created_at);
CREATE TABLE IF NOT EXISTS queue_dispatch (
 id INTEGER PRIMARY KEY, turn BIGINT NOT NULL, interactive_streak INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_tenant_turn (
 tenant TEXT NOT NULL, queue_class TEXT NOT NULL, last_turn BIGINT NOT NULL,
 PRIMARY KEY(tenant,queue_class)
);
CREATE TABLE IF NOT EXISTS steps (
 run_id TEXT NOT NULL, id TEXT NOT NULL, tool TEXT NOT NULL,
 args TEXT NOT NULL, depends_on TEXT NOT NULL, status TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
 lease_until REAL, lease_token TEXT, approved INTEGER NOT NULL DEFAULT 0,
 approval_required INTEGER NOT NULL DEFAULT 0,
 result TEXT, error TEXT, checkpoint TEXT NOT NULL DEFAULT '{}',
 ordinal INTEGER NOT NULL DEFAULT 0,
 deadline_at REAL,
 PRIMARY KEY(run_id,id),
 FOREIGN KEY(run_id) REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS steps_queue ON steps(status,available_at);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
 tenant TEXT NOT NULL, run_id TEXT NOT NULL, step_id TEXT,
 type TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id,id);
CREATE TABLE IF NOT EXISTS definitions (
 tenant TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
 version INTEGER NOT NULL, definition TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(tenant,kind,name,version)
);
CREATE TABLE IF NOT EXISTS memories (
 tenant TEXT NOT NULL, namespace TEXT NOT NULL, id TEXT NOT NULL,
 content TEXT NOT NULL, metadata TEXT NOT NULL, source_run_id TEXT,
 expires_at REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant,namespace,id)
);
CREATE INDEX IF NOT EXISTS memories_namespace ON memories(tenant,namespace,expires_at);
CREATE TABLE IF NOT EXISTS model_usage (
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, run_id TEXT, route TEXT NOT NULL,
 purpose TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
 charged_tokens INTEGER NOT NULL, cost_microusd INTEGER, status TEXT NOT NULL,
 created_at TEXT NOT NULL,
 FOREIGN KEY(run_id) REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS usage_run ON model_usage(tenant,run_id);
CREATE TABLE IF NOT EXISTS artifact_refs (
 tenant TEXT NOT NULL, artifact_id TEXT NOT NULL, run_id TEXT NOT NULL,
 namespace TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(tenant,artifact_id,run_id), FOREIGN KEY(run_id) REFERENCES runs(id)
);
CREATE TABLE IF NOT EXISTS mcp_connections (
 tenant TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL,
 definition TEXT NOT NULL, catalog TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant,id)
);
CREATE TABLE IF NOT EXISTS mcp_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL,
 connection_id TEXT NOT NULL, revision INTEGER NOT NULL,
 actor TEXT NOT NULL, action TEXT NOT NULL, timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_events_tenant ON mcp_events(tenant,id);
"""


SQLITE_TIMEOUT = 20


def enable_wal(conn: sqlite3.Connection, *, timeout: float = SQLITE_TIMEOUT) -> None:
    """Concurrent first opens can fail a journal upgrade without calling SQLite's busy handler."""
    deadline = monotonic() + timeout
    delay = 0.005
    conn.execute("PRAGMA busy_timeout=0")
    try:
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError as exc:
                # Extended SQLite result codes carry the primary code in the low byte.
                remaining = deadline - monotonic()
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or remaining <= 0:
                    raise
                sleep(min(delay, remaining))
                delay = min(delay * 2, 0.1)
            else:
                if mode != "wal":
                    raise sqlite3.OperationalError("SQLite did not enable WAL")
                return
    finally:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_TIMEOUT * 1000}")
