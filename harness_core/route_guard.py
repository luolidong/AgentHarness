"""Host-configured tenant/route admission, independent of model/provider SDKs.

All operations execute under the authenticated tenant lock and task epoch.
The failure breaker uses a sliding window, not automatic replay or half-open
probes. A completion deadline rejects late replies; it cannot cancel transport.
"""
import re


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS execution_route_policies(
        tenant TEXT NOT NULL REFERENCES control_tenants(tenant), route TEXT NOT NULL,
        max_calls_per_minute INTEGER NOT NULL CHECK(max_calls_per_minute BETWEEN 0 AND 10000),
        failure_threshold INTEGER NOT NULL CHECK(failure_threshold BETWEEN 0 AND 10000),
        cooldown_seconds INTEGER NOT NULL CHECK(cooldown_seconds BETWEEN 1 AND 3600),
        max_latency_ms INTEGER NOT NULL CHECK(max_latency_ms BETWEEN 0 AND 600000),
        PRIMARY KEY(tenant,route))""")
    db.execute("""CREATE TABLE IF NOT EXISTS execution_route_events(
        attempt_id TEXT PRIMARY KEY REFERENCES execution_attempts(id),
        tenant TEXT NOT NULL REFERENCES control_tenants(tenant), route TEXT NOT NULL,
        reserved_ms BIGINT NOT NULL, settled_ms BIGINT, max_latency_ms INTEGER NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS execution_route_reserved
        ON execution_route_events(tenant,route,reserved_ms)""")
    db.execute("""CREATE INDEX IF NOT EXISTS execution_route_settled
        ON execution_route_events(tenant,route,settled_ms)""")


def configure(db,tenant,route,*,max_calls_per_minute,failure_threshold,cooldown_seconds,max_latency_ms):
    if not isinstance(route,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}",route):
        raise ValueError("invalid host model route")
    for value,low,high in ((max_calls_per_minute,0,10000),(failure_threshold,0,10000),
                           (cooldown_seconds,1,3600),(max_latency_ms,0,600000)):
        if type(value) is not int or not low<=value<=high:
            raise ValueError("invalid route guard limit")
    if not db.execute("SELECT 1 FROM control_tenants WHERE tenant=?",(tenant,)).fetchone():
        raise ValueError("unknown tenant")
    db.execute("""INSERT INTO execution_route_policies VALUES(?,?,?,?,?,?)
        ON CONFLICT(tenant,route) DO UPDATE SET max_calls_per_minute=excluded.max_calls_per_minute,
        failure_threshold=excluded.failure_threshold,cooldown_seconds=excluded.cooldown_seconds,
        max_latency_ms=excluded.max_latency_ms""",
        (tenant,route,max_calls_per_minute,failure_threshold,cooldown_seconds,max_latency_ms))


def before_reserve(db,task_id,route):
    # The assignment was checked by the managed ledger before this call.
    policy=db.execute("""SELECT a.tenant,p.max_calls_per_minute,p.failure_threshold,p.cooldown_seconds,p.max_latency_ms
        FROM control_assignments a LEFT JOIN execution_route_policies p ON a.tenant=p.tenant AND p.route=?
        WHERE a.task_id=?""",(route,task_id)).fetchone()
    tenant=policy["tenant"]
    now=db.clock_ms()
    if policy["max_calls_per_minute"] is not None:
        if policy["max_calls_per_minute"]:
            n=db.execute("""SELECT count(*) AS n FROM execution_route_events
                WHERE tenant=? AND route=? AND reserved_ms>?""",(tenant,route,now-60000)).fetchone()["n"]
            if n>=policy["max_calls_per_minute"]:
                raise PermissionError("model route rate limit exhausted")
        if policy["failure_threshold"]:
            n=db.execute("""SELECT count(*) AS n FROM execution_route_events r
                JOIN execution_attempts e ON r.attempt_id=e.id
                WHERE r.tenant=? AND r.route=? AND r.settled_ms>? AND e.status IN ('failed','overrun')""",
                (tenant,route,now-policy["cooldown_seconds"]*1000)).fetchone()["n"]
            if n>=policy["failure_threshold"]:
                raise PermissionError("model route circuit open")
    return tenant,route,now,policy["max_latency_ms"] or 0


def record(db,attempt,admission):
    db.execute("""INSERT INTO execution_route_events(attempt_id,tenant,route,reserved_ms,max_latency_ms)
        VALUES(?,?,?,?,?)""",(attempt,*admission))


def outcome(db,task_id,attempt,status,latency_ms):
    # Pre-v4 reservations have no event: preserve their original debit/settle
    # contract. The ledger updates only the authorized, still-reserved attempt.
    row=db.execute("""SELECT r.max_latency_ms FROM execution_route_events r
        JOIN execution_attempts e ON e.id=r.attempt_id WHERE e.task_id=? AND r.attempt_id=?""",
        (task_id,attempt)).fetchone()
    if row and row["max_latency_ms"] and latency_ms>row["max_latency_ms"] and status=="succeeded":
        return "failed"
    return status


def settled(db,attempt):
    db.execute("UPDATE execution_route_events SET settled_ms=? WHERE attempt_id=?",(db.clock_ms(),attempt))
