"""Short transactional admission and dispatch operations shared by durable workers."""

from datetime import datetime


TERMINAL = "('completed','failed','cancelled')"
LOCAL_INTERACTIVE_TOOLS = frozenset({"math.calculate", "data.merge"})


def queue_wait_seconds(entered, ended) -> float | None:
    """Imported legacy timestamps may lack an offset or contain only the year."""
    if entered is None or ended is None:
        return None
    try:
        start = entered if isinstance(entered, datetime) else datetime.fromisoformat(entered)
        end = ended if isinstance(ended, datetime) else datetime.fromisoformat(ended)
        if start.tzinfo is None or end.tzinfo is None:
            return None
        return max(0.0, (end - start).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def workflow_class(steps):
    if len(steps) == 1 and steps[0].tool in LOCAL_INTERACTIVE_TOOLS and not steps[0].approval_required:
        return "interactive"
    return "batch"


def migrate_queue(conn, run_columns):
    # ALTER under the schema lock also works for pre-upgrade clients: their
    # inserts omit the new columns and receive the conservative batch default.
    if "queue_class" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN queue_class TEXT NOT NULL DEFAULT 'batch'")
    for column, event_types in (("first_claimed_at", "('started')"),
                                ("first_dispatched_at", "('started','approval_requested')")):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
            conn.execute(f"UPDATE runs SET {column}=(SELECT e.timestamp FROM events e "
                         f"WHERE e.run_id=runs.id AND e.type IN {event_types} ORDER BY e.id LIMIT 1)")
    conn.execute(f"CREATE INDEX IF NOT EXISTS runs_active_dispatch ON runs(queue_class,tenant,created_at,id) "
                 f"WHERE status NOT IN {TERMINAL}")
    conn.execute("CREATE INDEX IF NOT EXISTS steps_active_leases ON steps(run_id,lease_until) WHERE status='leased'")
    conn.execute("INSERT INTO queue_dispatch(id,turn,interactive_streak) VALUES(1,0,0) ON CONFLICT(id) DO NOTHING")


def join_rotation(conn, tenant, lane):
    # A newly active tenant joins behind tenants that have already been waiting.
    # Legacy clients still enter with the conservative defaults if no cursor exists.
    conn.execute(
        "INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) "
        "SELECT ?,?,turn FROM queue_dispatch WHERE id=1 AND NOT EXISTS "
        f"(SELECT 1 FROM runs WHERE tenant=? AND queue_class=? AND status NOT IN {TERMINAL}) "
        "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn",
        (tenant, lane, tenant, lane),
    )


def leave_rotation(conn, tenant, lane, *, postgres):
    # Two runs for the same tenant/lane can finish in separate transactions.
    # Lock their common cursor first, then use a fresh READ COMMITTED snapshot
    # to see the other transaction's terminal status before deleting it.
    if postgres:
        conn.execute("SELECT 1 FROM queue_tenant_turn WHERE tenant=? AND queue_class=? FOR UPDATE",
                     (tenant, lane)).fetchone()
    conn.execute("DELETE FROM queue_tenant_turn WHERE tenant=? AND queue_class=? AND NOT EXISTS "
                 f"(SELECT 1 FROM runs WHERE tenant=? AND queue_class=? AND status NOT IN {TERMINAL})",
                 (tenant, lane, tenant, lane))


def lock_dispatch(conn, postgres):
    # Idle PostgreSQL workers need no exclusive row lock. Workflow transitions
    # never take this dispatch lock, so unrelated updates remain independent.
    return conn.execute("SELECT turn,interactive_streak FROM queue_dispatch WHERE id=1 "
                        f"AND EXISTS (SELECT 1 FROM runs WHERE status NOT IN {TERMINAL})" +
                        (" FOR UPDATE" if postgres else "")).fetchone()


def select_run(conn, clock, *, state, postgres, reserved, burst):
    if reserved:
        active_interactive = conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM steps s JOIN runs r ON r.id=s.run_id "
            "WHERE s.status='leased' AND s.lease_until>? AND r.queue_class='interactive' "
            f"AND r.status NOT IN {TERMINAL} LIMIT ?) occupied", (clock, reserved),
        ).fetchone()[0]
        preferred = "interactive" if active_interactive < reserved and state["interactive_streak"] < burst else "batch"
        ordering = "CASE WHEN r.queue_class=? THEN 0 ELSE 1 END,COALESCE(t.last_turn,0)"
        parameters = (clock, clock, clock, preferred)
    else:
        ordering = "COALESCE((SELECT MAX(q.last_turn) FROM queue_tenant_turn q WHERE q.tenant=r.tenant),0)"
        parameters = (clock, clock, clock)
    dependencies = ("jsonb_array_elements_text(s.depends_on::jsonb) AS dep(id)" if postgres
                    else "json_each(s.depends_on) AS dep")
    dependency_id = "dep.id" if postgres else "dep.value"
    # An expired lease or absolute deadline must be eligible for housekeeping
    # even if its dependencies would block a new execution.
    return conn.execute(
        "SELECT r.id,r.tenant,r.queue_class FROM runs r LEFT JOIN queue_tenant_turn t "
        "ON t.tenant=r.tenant AND t.queue_class=r.queue_class "
        f"WHERE r.status NOT IN {TERMINAL} AND EXISTS (SELECT 1 FROM steps s WHERE s.run_id=r.id AND ("
        "(s.status='leased' AND s.lease_until<?) OR (s.status='pending' AND s.available_at<=? AND ("
        "(s.deadline_at IS NOT NULL AND s.deadline_at<=?) OR NOT EXISTS ("
        f"SELECT 1 FROM {dependencies} LEFT JOIN steps d ON d.run_id=s.run_id AND d.id={dependency_id} "
        "WHERE d.status IS NULL OR d.status<>'completed'))))) "
        f"ORDER BY {ordering},r.created_at,r.id LIMIT 1" + (" FOR UPDATE OF r SKIP LOCKED" if postgres else ""),
        parameters,
    ).fetchone()


def record_dispatch(conn, row, state, burst):
    next_turn = state["turn"] + 1
    streak = min(burst, state["interactive_streak"] + 1) if row["queue_class"] == "interactive" else 0
    conn.execute("UPDATE queue_dispatch SET turn=?,interactive_streak=? WHERE id=1", (next_turn, streak))
    conn.execute("INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) VALUES(?,?,?) "
                 "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn",
                 (row["tenant"], row["queue_class"], next_turn))
