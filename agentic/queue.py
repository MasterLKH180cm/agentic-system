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


def trigger_exists(conn, postgres, table, name):
    if postgres:
        return conn.execute("SELECT 1 FROM pg_trigger WHERE tgrelid=CAST(? AS regclass) AND tgname=?",
                            (table, name)).fetchone() is not None
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? AND name=?",
                        (table, name)).fetchone() is not None


def install_dispatch_timestamps(conn, postgres):
    # Pre-upgrade writers already append these events while holding the run lock.
    # A database trigger also covers them throughout a rolling deployment.
    name = "agent_queue_dispatch_time"
    if trigger_exists(conn, postgres, "events", name):
        return
    for column, event_types in (("first_claimed_at", "('started')"),
                                ("first_dispatched_at", "('started','approval_requested')")):
        conn.execute(f"UPDATE runs SET {column}=(SELECT e.timestamp FROM events e "
                     f"WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type IN {event_types} "
                     f"ORDER BY e.id LIMIT 1) WHERE {column} IS NULL AND EXISTS (SELECT 1 FROM events e "
                     f"WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type IN {event_types})")
    update = ("UPDATE runs SET first_dispatched_at=COALESCE(first_dispatched_at,NEW.timestamp), "
              "first_claimed_at=CASE WHEN NEW.type='started' THEN COALESCE(first_claimed_at,NEW.timestamp) "
              "ELSE first_claimed_at END WHERE id=NEW.run_id AND tenant=NEW.tenant AND "
              "(first_dispatched_at IS NULL OR (NEW.type='started' AND first_claimed_at IS NULL))")
    event_filter = "NEW.type IN ('started','approval_requested')"
    if postgres:
        conn.execute(f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                     f"BEGIN {update}; RETURN NULL; END; $$")
        conn.execute(f"CREATE TRIGGER {name} AFTER INSERT ON events FOR EACH ROW WHEN ({event_filter}) "
                     f"EXECUTE FUNCTION {name}()")
    else:
        conn.execute(f"CREATE TRIGGER {name} AFTER INSERT ON events WHEN {event_filter} BEGIN {update}; END")


def migrate_queue(conn, run_columns, postgres):
    # ALTER under the schema lock also works for pre-upgrade clients: their
    # inserts omit the new columns and receive the conservative batch default.
    if "queue_class" not in run_columns:
        conn.execute("ALTER TABLE runs ADD COLUMN queue_class TEXT NOT NULL DEFAULT 'batch'")
    for column in ("first_claimed_at", "first_dispatched_at"):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
    install_dispatch_timestamps(conn, postgres)
    install_cursor_retirement(conn, postgres)
    conn.execute(f"CREATE INDEX IF NOT EXISTS runs_active_dispatch ON runs(queue_class,tenant,created_at,id) "
                 f"WHERE status NOT IN {TERMINAL}")
    conn.execute("CREATE INDEX IF NOT EXISTS steps_active_leases ON steps(run_id,lease_until) WHERE status='leased'")
    conn.execute("INSERT INTO queue_dispatch(id,turn,interactive_streak) VALUES(1,0,0) ON CONFLICT(id) DO NOTHING")


def join_rotation(conn, tenant, scope):
    # A '*' cursor is shared by all work for a tenant when reservations are off.
    # New arrivals cannot reset an active cursor, including when a second class
    # joins. An inactive scope (e.g. drained by a pre-upgrade worker) rejoins now.
    conn.execute(
        "INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) "
        "SELECT ?,?,turn FROM queue_dispatch WHERE id=1 "
        "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn "
        "WHERE NOT EXISTS (SELECT 1 FROM runs WHERE tenant=? AND (?='*' OR queue_class=?) "
        f"AND status NOT IN {TERMINAL})",
        (tenant, scope, tenant, scope, scope),
    )


def install_cursor_retirement(conn, postgres):
    name = "agent_queue_retire_cursor"
    if trigger_exists(conn, postgres, "runs", name):
        return
    idle = ("NOT EXISTS (SELECT 1 FROM runs r WHERE r.tenant=queue_tenant_turn.tenant "
            "AND (queue_tenant_turn.queue_class='*' OR r.queue_class=queue_tenant_turn.queue_class) "
            f"AND r.status NOT IN {TERMINAL})")
    conn.execute(f"DELETE FROM queue_tenant_turn WHERE {idle}")
    classes = "tenant=NEW.tenant AND queue_class IN (NEW.queue_class,'*')"
    retire = f"DELETE FROM queue_tenant_turn WHERE {classes} AND {idle}"
    became_terminal = f"NEW.status IN {TERMINAL} AND OLD.status NOT IN {TERMINAL}"
    if postgres:
        # Serialize terminal transitions of the same tenant and class. The
        # following DELETE then sees the peer's committed run state.
        conn.execute(f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                     f"PERFORM 1 FROM queue_tenant_turn WHERE {classes} ORDER BY queue_class FOR UPDATE; "
                     f"{retire}; RETURN NULL; END; $$")
        conn.execute(f"CREATE TRIGGER {name} AFTER UPDATE OF status ON runs FOR EACH ROW WHEN ({became_terminal}) "
                     f"EXECUTE FUNCTION {name}()")
    else:
        conn.execute(f"CREATE TRIGGER {name} AFTER UPDATE OF status ON runs WHEN {became_terminal} BEGIN {retire}; END")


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
        ordering = "COALESCE(t.last_turn,0)"
        parameters = (clock, clock, clock)
    cursor_class = "r.queue_class" if reserved else "'*'"
    dependencies = ("jsonb_array_elements_text(s.depends_on::jsonb) AS dep(id)" if postgres
                    else "json_each(s.depends_on) AS dep")
    dependency_id = "dep.id" if postgres else "dep.value"
    # An expired lease or absolute deadline must be eligible for housekeeping
    # even if its dependencies would block a new execution.
    return conn.execute(
        "SELECT r.id,r.tenant,r.queue_class FROM runs r LEFT JOIN queue_tenant_turn t "
        f"ON t.tenant=r.tenant AND t.queue_class={cursor_class} "
        f"WHERE r.status NOT IN {TERMINAL} AND EXISTS (SELECT 1 FROM steps s WHERE s.run_id=r.id AND ("
        "(s.status='leased' AND s.lease_until<?) OR (s.status='pending' AND s.available_at<=? AND ("
        "(s.deadline_at IS NOT NULL AND s.deadline_at<=?) OR NOT EXISTS ("
        f"SELECT 1 FROM {dependencies} LEFT JOIN steps d ON d.run_id=s.run_id AND d.id={dependency_id} "
        "WHERE d.status IS NULL OR d.status<>'completed'))))) "
        f"ORDER BY {ordering},r.created_at,r.id LIMIT 1" + (" FOR UPDATE OF r SKIP LOCKED" if postgres else ""),
        parameters,
    ).fetchone()


def record_dispatch(conn, row, state, burst, reserved):
    next_turn = state["turn"] + 1
    streak = min(burst, state["interactive_streak"] + 1) if row["queue_class"] == "interactive" else 0
    conn.execute("UPDATE queue_dispatch SET turn=?,interactive_streak=? WHERE id=1", (next_turn, streak))
    conn.execute("INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) VALUES(?,?,?) "
                 "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn",
                 (row["tenant"], row["queue_class"] if reserved else "*", next_turn))
