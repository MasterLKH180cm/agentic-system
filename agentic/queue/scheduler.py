"""Short transactional admission and dispatch operations shared by durable workers."""

from datetime import datetime
from functools import lru_cache
from string import Template


TERMINAL = "('completed','failed','cancelled')"
# Only fixed scheduler grammar can enter the statements. Jobs, clocks and
# tenant identifiers are always supplied as driver parameters.
COUNT_ACTIVE = Template("SELECT COUNT(*) FROM runs WHERE status NOT IN $terminal").substitute(terminal=TERMINAL)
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
    conn.execute(
        "UPDATE runs SET first_claimed_at=(SELECT e.timestamp FROM events e "
        "WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type='started' ORDER BY e.id LIMIT 1) "
        "WHERE first_claimed_at IS NULL AND EXISTS (SELECT 1 FROM events e "
        "WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type='started')"
    )
    conn.execute(
        "UPDATE runs SET first_dispatched_at=(SELECT e.timestamp FROM events e "
        "WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type IN ('started','approval_requested') "
        "ORDER BY e.id LIMIT 1) WHERE first_dispatched_at IS NULL AND EXISTS (SELECT 1 FROM events e "
        "WHERE e.run_id=runs.id AND e.tenant=runs.tenant AND e.type IN ('started','approval_requested'))"
    )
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
        Template("INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) "
        "SELECT ?,?,turn FROM queue_dispatch WHERE id=1 "
        "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn "
        "WHERE NOT EXISTS (SELECT 1 FROM runs WHERE tenant=? AND (?='*' OR queue_class=?) "
        "AND status NOT IN $terminal)").substitute(terminal=TERMINAL),
        (tenant, scope, tenant, scope, scope),
    )


def install_cursor_retirement(conn, postgres):
    name = "agent_queue_retire_cursor"
    if trigger_exists(conn, postgres, "runs", name):
        return
    idle = Template("NOT EXISTS (SELECT 1 FROM runs r WHERE r.tenant=queue_tenant_turn.tenant "
            "AND (queue_tenant_turn.queue_class='*' OR r.queue_class=queue_tenant_turn.queue_class) "
            "AND r.status NOT IN $terminal)").substitute(terminal=TERMINAL)
    cleanup = Template("DELETE FROM queue_tenant_turn WHERE $scope $idle")
    conn.execute(cleanup.substitute(scope="", idle=idle))
    classes = "tenant=NEW.tenant AND queue_class IN (NEW.queue_class,'*')"
    retire = cleanup.substitute(scope=classes + " AND", idle=idle)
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
    lock = " FOR UPDATE" if postgres else ""
    statement = Template(
        "SELECT turn,interactive_streak FROM queue_dispatch WHERE id=1 "
        "AND EXISTS (SELECT 1 FROM runs WHERE status NOT IN $terminal)$lock"
    ).substitute(terminal=TERMINAL, lock=lock)
    return conn.execute(statement).fetchone()


def select_run(conn, clock, *, state, postgres, reserved, burst):
    parameters = (clock, clock, clock)
    if reserved:
        occupied = Template(
            "SELECT COUNT(*) FROM (SELECT 1 FROM steps s JOIN runs r ON r.id=s.run_id "
            "WHERE s.status='leased' AND s.lease_until>? AND r.queue_class='interactive' "
            "AND r.status NOT IN $terminal LIMIT ?) occupied"
        ).substitute(terminal=TERMINAL)
        active = conn.execute(occupied, (clock, reserved)).fetchone()[0]
        preferred = "interactive" if active < reserved and state["interactive_streak"] < burst else "batch"
        parameters += (preferred,)
    return conn.execute(_dispatch_sql(postgres, bool(reserved)), parameters).fetchone()


@lru_cache(maxsize=4)
def _dispatch_sql(postgres: bool, reserved: bool) -> str:
    """Choose dialect and fairness clauses independently of the tenant or job."""
    # Expired leases and deadlines are eligible even with blocked dependencies.
    return Template(
        "SELECT r.id,r.tenant,r.queue_class FROM runs r LEFT JOIN queue_tenant_turn t "
        "ON t.tenant=r.tenant AND t.queue_class=$cursor_class "
        "WHERE r.status NOT IN $terminal AND EXISTS (SELECT 1 FROM steps s WHERE s.run_id=r.id AND ("
        "(s.status='leased' AND s.lease_until<?) OR (s.status='pending' AND s.available_at<=? AND ("
        "(s.deadline_at IS NOT NULL AND s.deadline_at<=?) OR NOT EXISTS ("
        "SELECT 1 FROM $dependencies LEFT JOIN steps d ON d.run_id=s.run_id AND d.id=$dependency_id "
        "WHERE d.status IS NULL OR d.status<>'completed'))))) "
        "ORDER BY $preference COALESCE(t.last_turn,0),r.created_at,r.id LIMIT 1$lock"
    ).substitute(
        terminal=TERMINAL,
        cursor_class="r.queue_class" if reserved else "'*'",
        dependencies="jsonb_array_elements_text(s.depends_on::jsonb) AS dep(id)" if postgres else "json_each(s.depends_on) AS dep",
        dependency_id="dep.id" if postgres else "dep.value",
        preference="CASE WHEN r.queue_class=? THEN 0 ELSE 1 END," if reserved else "",
        lock=" FOR UPDATE OF r SKIP LOCKED" if postgres else "",
    )


def record_dispatch(conn, row, state, burst, reserved):
    next_turn = state["turn"] + 1
    streak = min(burst, state["interactive_streak"] + 1) if row["queue_class"] == "interactive" else 0
    conn.execute("UPDATE queue_dispatch SET turn=?,interactive_streak=? WHERE id=1", (next_turn, streak))
    conn.execute("INSERT INTO queue_tenant_turn(tenant,queue_class,last_turn) VALUES(?,?,?) "
                 "ON CONFLICT(tenant,queue_class) DO UPDATE SET last_turn=excluded.last_turn",
                 (row["tenant"], row["queue_class"] if reserved else "*", next_turn))
