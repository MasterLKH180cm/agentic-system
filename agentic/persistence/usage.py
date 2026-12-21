"""Transactional usage operations for the workflow store."""

from __future__ import annotations

import json
import math
import uuid


from agentic.persistence.common import BudgetExceeded, LeaseLost, stamp


class UsageStore:
    def remaining_model_tokens(self, tenant: str, run_id: str | None, default_limit: int) -> int:
        """Packing hint only; the following atomic reservation is authoritative."""
        if run_id is None:
            return default_limit
        with self.connect(read_only=True) as db:
            row = db.execute(
                "SELECT specification,status FROM runs WHERE tenant=? AND id=?", (tenant, run_id)
            ).fetchone()
            if row is None or row["status"] in {"failed", "completed", "cancelled"}:
                raise LeaseLost("Model packing requires an active tenant workflow")
            specification = json.loads(row["specification"])
            used = int(
                db.execute(
                    "SELECT COALESCE(SUM(charged_tokens),0) FROM model_usage WHERE tenant=? AND run_id=?",
                    (tenant, run_id),
                ).fetchone()[0]
            )
            remaining = specification.get("max_model_tokens", default_limit) - used
            if remaining <= 0:
                raise BudgetExceeded("Workflow model budget is exhausted")
            return remaining

    def reserve_usage(
        self,
        tenant: str,
        run_id: str | None,
        route: str,
        purpose: str,
        tokens: int,
        cost_microusd: int | None,
        *,
        default_limit: int = 12000,
    ) -> str:
        reservation = uuid.uuid4().hex
        with self._run_connection(run_id, tenant=tenant) as conn:
            conn.execute("BEGIN IMMEDIATE")
            specification = {}
            if run_id:
                row = conn.execute(
                    "SELECT specification,status FROM runs WHERE tenant=? AND id=?",
                    (tenant, run_id),
                ).fetchone()
                if row is None or row["status"] in {"failed", "completed", "cancelled"}:
                    raise LeaseLost("Model request requires an active tenant workflow")
                specification = json.loads(row["specification"])
                usage = conn.execute(
                    "SELECT COALESCE(SUM(charged_tokens),0) AS spent_tokens,"
                    "COALESCE(SUM(cost_microusd),0) AS spent_cost "
                    "FROM model_usage WHERE tenant=? AND run_id=?",
                    (tenant, run_id),
                ).fetchone()
                spent_tokens, spent_cost = int(usage["spent_tokens"]), int(usage["spent_cost"])
            else:
                spent_tokens, spent_cost = 0, 0
            budget = specification.get("max_model_tokens", default_limit)
            cost_budget = specification.get("max_cost_usd")
            if tokens < 0 or spent_tokens + tokens > budget:
                raise BudgetExceeded("Token reservation would exceed the workflow budget")
            if cost_budget is not None and (
                cost_microusd is None or spent_cost + cost_microusd > math.floor(cost_budget * 1_000_000)
            ):
                raise BudgetExceeded("Cost reservation requires prices and sufficient workflow budget")
            conn.execute(
                "INSERT INTO model_usage(id,tenant,run_id,route,purpose,charged_tokens,cost_microusd,status,created_at) "
                "VALUES(?,?,?,?,?,?,?,'reserved',?)",
                (reservation, tenant, run_id, route, purpose, tokens, cost_microusd, stamp()),
            )
            if run_id:
                self.event(conn, tenant, run_id, None, "model_reserved", {"route": route, "purpose": purpose})
        return reservation

    def settle_usage(
        self,
        reservation: str,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_microusd: int | None = None,
        status: str = "reported",
    ) -> None:
        with self.connect(read_only=True) as conn:
            owner = conn.execute(
                "SELECT run_id,tenant FROM model_usage WHERE id=?", (reservation,)
            ).fetchone()
        if owner is None:
            return
        with self._run_connection(owner["run_id"], tenant=owner["tenant"]) as conn:
            # The reserved-state check, final charge and event are one transition.
            # Retried or concurrent settlement must preserve the first result.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM model_usage WHERE id=?", (reservation,)).fetchone()
            if not row or row["status"] != "reserved":
                return
            reported = input_tokens is not None and output_tokens is not None
            conn.execute(
                "UPDATE model_usage SET input_tokens=?,output_tokens=?,charged_tokens=?,cost_microusd=?,status=? WHERE id=?",
                (
                    input_tokens,
                    output_tokens,
                    input_tokens + output_tokens if reported else row["charged_tokens"],
                    cost_microusd if reported else row["cost_microusd"],
                    status,
                    reservation,
                ),
            )
            if row["run_id"]:
                self.event(
                    conn,
                    row["tenant"],
                    row["run_id"],
                    None,
                    "model_usage",
                    {
                        "route": row["route"],
                        "purpose": row["purpose"],
                        "status": status,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    },
                )

    def usage(self, tenant: str, run_id: str | None = None, *, namespaces: list[str] | None = None) -> dict:
        sql = "SELECT model_usage.* FROM model_usage WHERE model_usage.tenant=?"
        args = [tenant]
        if run_id is not None:
            sql += " AND model_usage.run_id=?"
            args.append(run_id)
        if namespaces is not None:
            # Bind namespace values in SQL before returning records or totals.
            # Unbound usage has no workflow namespace and is excluded. Both
            # sides of the join are tenant-scoped, including legacy default runs.
            if namespaces:
                namespace = (
                    "CASE WHEN jsonb_exists(r.specification::jsonb,'memory_namespace') "
                    "THEN r.specification::jsonb->>'memory_namespace' ELSE 'default' END"
                    if self.is_postgres
                    else "CASE WHEN json_type(r.specification,'$.memory_namespace') IS NULL "
                    "THEN 'default' ELSE json_extract(r.specification,'$.memory_namespace') END"
                )
                sql += (
                    " AND EXISTS (SELECT 1 FROM runs r WHERE r.id=model_usage.run_id "
                    "AND r.tenant=model_usage.tenant AND "
                    + namespace
                    + " IN ("
                    + ",".join("?" for _ in namespaces)
                    + "))"
                )
                args.extend(namespaces)
            else:
                sql += " AND 1=0"
        with self.connect(read_only=True) as conn:
            records = [
                dict(row)
                for row in conn.execute(sql + " ORDER BY model_usage.created_at,model_usage.id", args)
            ]
        known_cost = sum(row["cost_microusd"] or 0 for row in records) / 1_000_000
        cost_complete = all(row["cost_microusd"] is not None for row in records)
        return {
            "calls": records,
            "charged_tokens": sum(row["charged_tokens"] for row in records),
            "estimated_cost_usd": known_cost if cost_complete else None,
            "known_cost_usd": known_cost,
            "cost_complete": cost_complete,
            "usage_complete": all(row["status"] == "reported" for row in records),
        }

    def register_artifact(self, job: dict, reference: dict) -> bool:
        with self._run_connection(job["run_id"], tenant=job["tenant"]) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._owns(conn, job):
                return False
            conn.execute(
                "INSERT INTO artifact_refs(tenant,artifact_id,run_id,namespace,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(tenant,artifact_id,run_id) DO NOTHING",
                (
                    job["tenant"],
                    reference["artifact_id"],
                    job["run_id"],
                    job.get("specification", {}).get("memory_namespace", "default"),
                    stamp(),
                ),
            )
            return True

    def artifact_namespaces(self, tenant: str, artifact_id: str) -> list[str]:
        with self.connect(read_only=True) as conn:
            return [
                row["namespace"]
                for row in conn.execute(
                    "SELECT namespace FROM artifact_refs WHERE tenant=? AND artifact_id=?",
                    (tenant, artifact_id),
                )
            ]
