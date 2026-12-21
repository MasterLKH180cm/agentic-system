"""Transactional registry operations for the workflow store."""

from __future__ import annotations

import json
import re
import time

from agentic.schemas import NAME_PATTERN

from agentic.persistence.common import MCPRevisionConflict, stamp


class RegistryStore:
    def register(self, tenant: str, kind: str, definition: dict) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                "SELECT 1 FROM definitions WHERE tenant=? AND kind=? AND name=? AND version=?",
                (tenant, kind, definition["name"], definition["version"]),
            ).fetchone()
            if exists:
                raise ValueError("Definition versions are immutable")
            conn.execute(
                "INSERT INTO definitions(tenant,kind,name,version,definition,created_at) VALUES(?,?,?,?,?,?)",
                (tenant, kind, definition["name"], definition["version"], json.dumps(definition), stamp()),
            )
        return definition

    def definition(self, tenant: str, kind: str, name: str, version: int | None = None) -> dict | None:
        with self.connect(read_only=True) as conn:
            sql = "SELECT definition FROM definitions WHERE tenant=? AND kind=? AND name=?"
            args = [tenant, kind, name]
            if version is not None:
                sql += " AND version=?"
                args.append(version)
            row = conn.execute(sql + " ORDER BY version DESC LIMIT 1", args).fetchone()
            return json.loads(row["definition"]) if row else None

    def definitions(self, tenant: str, kind: str) -> list[dict]:
        with self.connect(read_only=True) as conn:
            return [
                json.loads(row["definition"])
                for row in conn.execute(
                    "SELECT definition FROM definitions WHERE tenant=? AND kind=? "
                    "ORDER BY name,version DESC LIMIT 300",
                    (tenant, kind),
                )
            ]

    @staticmethod
    def _mcp_row(row) -> dict | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "revision": row["revision"],
            "definition": json.loads(row["definition"]),
            "catalog": json.loads(row["catalog"]),
            "deleted": bool(row["deleted"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _mcp_json(value: dict) -> str:
        if not isinstance(value, dict):
            raise ValueError("MCP configuration requires a JSON object")
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > 262_144:
                raise ValueError("MCP configuration exceeds its size limit")
        except (TypeError, UnicodeError, RecursionError) as exc:
            raise ValueError("MCP configuration must be bounded JSON") from exc
        return encoded

    @staticmethod
    def _mcp_identity(connection_id: str, expected_revision: int, actor: str) -> None:
        if not isinstance(connection_id, str) or re.fullmatch(NAME_PATTERN, connection_id) is None:
            raise ValueError("Invalid MCP connection identifier")
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**31 - 1:
            raise ValueError("Invalid MCP expected revision")
        if not isinstance(actor, str) or not actor or len(actor) > 512:
            raise ValueError("Invalid MCP configuration actor")

    def mcp_list(self, tenant: str) -> list[dict]:
        """Read committed configuration for this process; no process-local cache."""
        with self.connect(read_only=True) as conn:
            return [
                self._mcp_row(row)
                for row in conn.execute(
                    "SELECT * FROM mcp_connections WHERE tenant=? AND deleted=0 ORDER BY id",
                    (tenant,),
                )
            ]

    def mcp_get(self, tenant: str, connection_id: str) -> dict | None:
        # Tombstones remain visible to the runtime so it can distinguish a
        # revoked connection from a new record with the same name.
        with self.connect(read_only=True) as conn:
            return self._mcp_row(
                conn.execute(
                    "SELECT * FROM mcp_connections WHERE tenant=? AND id=?",
                    (tenant, connection_id),
                ).fetchone()
            )

    def _mcp_put(
        self,
        conn,
        tenant: str,
        connection_id: str,
        definition: dict,
        catalog: dict,
        expected_revision: int,
        actor: str,
        action: str,
    ) -> dict:
        self._mcp_identity(connection_id, expected_revision, actor)
        if action not in {"create", "update", "discover", "import"}:
            raise ValueError("Invalid MCP configuration action")
        definition_json, catalog_json = self._mcp_json(definition), self._mcp_json(catalog)
        row = conn.execute(
            "SELECT * FROM mcp_connections WHERE tenant=? AND id=?", (tenant, connection_id)
        ).fetchone()
        if row is None:
            if expected_revision != 0:
                raise MCPRevisionConflict("MCP connection revision changed; reload before saving")
            count = conn.execute(
                "SELECT COUNT(*) FROM mcp_connections WHERE tenant=? AND deleted=0", (tenant,)
            ).fetchone()[0]
            if count >= 32:
                raise ValueError("MCP connection limit reached")
            revision, created = 1, stamp()
            conn.execute(
                "INSERT INTO mcp_connections(tenant,id,revision,definition,catalog,deleted,created_at,updated_at) "
                "VALUES(?,?,?,?,?,0,?,?)",
                (tenant, connection_id, revision, definition_json, catalog_json, created, created),
            )
        else:
            if row["deleted"] or expected_revision != row["revision"]:
                raise MCPRevisionConflict(
                    "MCP connection revision changed or was deleted; reload before saving"
                )
            revision, created = row["revision"] + 1, row["created_at"]
            conn.execute(
                "UPDATE mcp_connections SET revision=?,definition=?,catalog=?,updated_at=? "
                "WHERE tenant=? AND id=? AND revision=? AND deleted=0",
                (revision, definition_json, catalog_json, stamp(), tenant, connection_id, expected_revision),
            )
        conn.execute(
            "INSERT INTO mcp_events(tenant,connection_id,revision,actor,action,timestamp) VALUES(?,?,?,?,?,?)",
            (tenant, connection_id, revision, actor, action, stamp()),
        )
        return self._mcp_row(
            conn.execute(
                "SELECT * FROM mcp_connections WHERE tenant=? AND id=?", (tenant, connection_id)
            ).fetchone()
        )

    def mcp_put(
        self,
        tenant: str,
        connection_id: str,
        definition: dict,
        catalog: dict,
        expected_revision: int,
        actor: str,
        action: str = "update",
    ) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._mcp_put(
                conn, tenant, connection_id, definition, catalog, expected_revision, actor, action
            )

    def mcp_import(self, tenant: str, entries: list[dict], actor: str) -> list[dict]:
        """Merge only named records, with all revisions checked in one transaction."""
        if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
            raise ValueError("MCP import requires 1..32 connections")
        identifiers = [entry.get("id") for entry in entries if isinstance(entry, dict)]
        if len(identifiers) != len(entries) or any(not isinstance(value, str) for value in identifiers):
            raise ValueError("Invalid MCP import entries")
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("MCP import connection identifiers must be unique")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return [
                self._mcp_put(
                    conn,
                    tenant,
                    entry["id"],
                    entry["definition"],
                    entry["catalog"],
                    entry["expected_revision"],
                    actor,
                    "import",
                )
                for entry in entries
            ]

    def mcp_delete(self, tenant: str, connection_id: str, expected_revision: int, actor: str) -> dict:
        self._mcp_identity(connection_id, expected_revision, actor)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM mcp_connections WHERE tenant=? AND id=?", (tenant, connection_id)
            ).fetchone()
            if row is None or row["deleted"] or row["revision"] != expected_revision:
                raise MCPRevisionConflict(
                    "MCP connection revision changed or was deleted; reload before deleting"
                )
            revision = row["revision"] + 1
            conn.execute(
                "UPDATE mcp_connections SET revision=?,deleted=1,updated_at=? WHERE tenant=? AND id=?",
                (revision, stamp(), tenant, connection_id),
            )
            conn.execute(
                "INSERT INTO mcp_events(tenant,connection_id,revision,actor,action,timestamp) VALUES(?,?,?,?,?,?)",
                (tenant, connection_id, revision, actor, "delete", stamp()),
            )
            return {"id": connection_id, "revision": revision, "deleted": True}

    def mcp_events(self, tenant: str, after: int = 0, limit: int = 100) -> list[dict]:
        if (
            type(after) is not int
            or not 0 <= after <= 2**63 - 1
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise ValueError("Invalid MCP event pagination")
        with self.connect(read_only=True) as conn:
            return [
                {
                    name: row[name]
                    for name in ("id", "connection_id", "revision", "actor", "action", "timestamp")
                }
                for row in conn.execute(
                    "SELECT * FROM mcp_events WHERE tenant=? AND id>? ORDER BY id LIMIT ?",
                    (tenant, after, limit),
                )
            ]

    def put_memory(self, tenant: str, namespace: str, record_id: str, record) -> dict:
        now = stamp()
        expires = time.time() + record.ttl_seconds if record.ttl_seconds else None
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                record.source_run_id
                and conn.execute(
                    "SELECT 1 FROM runs WHERE tenant=? AND id=?",
                    (tenant, record.source_run_id),
                ).fetchone()
                is None
            ):
                raise ValueError("Memory provenance must reference this tenant's workflow")
            conn.execute(
                "INSERT INTO memories(tenant,namespace,id,content,metadata,source_run_id,expires_at,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant,namespace,id) DO UPDATE SET "
                "content=excluded.content,metadata=excluded.metadata,source_run_id=excluded.source_run_id,"
                "expires_at=excluded.expires_at,updated_at=excluded.updated_at",
                (
                    tenant,
                    namespace,
                    record_id,
                    record.content,
                    json.dumps(record.metadata),
                    record.source_run_id,
                    expires,
                    now,
                    now,
                ),
            )
        return self.memory(tenant, namespace, record_id)

    @staticmethod
    def _memory_row(row) -> dict:
        return {**dict(row), "metadata": json.loads(row["metadata"])}

    def memory(self, tenant: str, namespace: str, record_id: str) -> dict | None:
        with self.connect(read_only=True) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE tenant=? AND namespace=? AND id=? "
                "AND (expires_at IS NULL OR expires_at>?)",
                (tenant, namespace, record_id, time.time()),
            ).fetchone()
            return self._memory_row(row) if row else None

    def memory_candidates(self, tenant: str, namespace: str, terms: list[str]) -> list[dict]:
        sql = "SELECT * FROM memories WHERE tenant=? AND namespace=? AND (expires_at IS NULL OR expires_at>?)"
        args: list = [tenant, namespace, time.time()]
        if terms:
            sql += " AND (" + " OR ".join("LOWER(content) LIKE ?" for _ in terms) + ")"
            args.extend("%" + term.replace("%", "").replace("_", "") + "%" for term in terms)
        sql += " ORDER BY updated_at DESC,id LIMIT 500"
        with self.connect(read_only=True) as conn:
            return [self._memory_row(row) for row in conn.execute(sql, args)]

    def delete_memory(self, tenant: str, namespace: str, record_id: str) -> bool:
        with self.connect() as conn:
            return (
                conn.execute(
                    "DELETE FROM memories WHERE tenant=? AND namespace=? AND id=?",
                    (tenant, namespace, record_id),
                ).rowcount
                > 0
            )
