"""Bounded queue state and event reads for an already-authorized workflow stream."""
import json


def read_stream_page(store, tenant: str, run_id: str, cursor: int):
    """Return events and status from one snapshot so terminal delivery cannot skip events."""
    with store.connect(read_only=True) as conn:
        run = conn.execute(
            "SELECT id,status,created_at,updated_at,queue_class,first_dispatched_at,first_claimed_at "
            "FROM runs WHERE tenant=? AND id=?", (tenant, run_id),
        ).fetchone()
        if run is None:
            return None
        rows = conn.execute(
            "SELECT id,timestamp,tenant,run_id,step_id,type,payload FROM events "
            "WHERE tenant=? AND run_id=? AND id>? ORDER BY id LIMIT 201", (tenant, run_id, cursor),
        )
        pending = [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]
        steps = conn.execute("SELECT id,status FROM steps WHERE run_id=? ORDER BY ordinal,id", (run_id,))
        return pending, {**dict(run), "steps": [dict(step) for step in steps]}
