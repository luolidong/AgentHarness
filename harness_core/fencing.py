"""Persistent worker execution fences; no service or business imports.

An epoch and random claim ID are scoped to one enrolled task. All managed
worker task operations validate them in the same serialized DB transaction.
Only the scheduler/Host can acquire, release or recover a fence.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class LeasePolicy:
    seconds: int = 30
    max_recoveries: int = 2

    def __post_init__(self):
        if type(self.seconds) is not int or not 3 <= self.seconds <= 300:
            raise ValueError("lease must be 3..300 seconds")
        if type(self.max_recoveries) is not int or not 0 <= self.max_recoveries <= 10:
            raise ValueError("automatic recoveries must be 0..10")


@dataclass(frozen=True)
class LeaseFence:
    task_id: str
    claim_id: str
    generation: int


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS control_fences(
        task_id TEXT PRIMARY KEY REFERENCES control_assignments(task_id),
        seconds INTEGER NOT NULL CHECK(seconds BETWEEN 3 AND 300),
        max_recoveries INTEGER NOT NULL CHECK(max_recoveries BETWEEN 0 AND 10),
        recoveries INTEGER NOT NULL DEFAULT 0,
        generation BIGINT NOT NULL DEFAULT 0,
        claim_id TEXT, expires_ms BIGINT,
        CHECK((claim_id IS NULL AND expires_ms IS NULL) OR
              (claim_id IS NOT NULL AND expires_ms IS NOT NULL)))""")
    db.execute("CREATE INDEX IF NOT EXISTS control_fence_expiry ON control_fences(expires_ms)")


def row(db,task_id):
    return db.execute("SELECT * FROM control_fences WHERE task_id=?",(task_id,)).fetchone()


def enroll(db,task_id,policy):
    if not isinstance(policy,LeasePolicy):
        raise ValueError("host lease policy required")
    db.execute("INSERT INTO control_fences(task_id,seconds,max_recoveries) VALUES(?,?,?)",
               (task_id,policy.seconds,policy.max_recoveries))


def acquire(db,task_id,claim_id):
    current=row(db,task_id)
    if current is None:
        return None,None
    if current["claim_id"] is not None:
        raise RuntimeError("previous fence not released")
    generation=current["generation"]+1
    db.execute("UPDATE control_fences SET claim_id=?,generation=?,expires_ms=? WHERE task_id=?",
               (claim_id,generation,db.clock_ms()+current["seconds"]*1000,task_id))
    return LeaseFence(task_id,claim_id,generation),current["seconds"]


def require(db,task_id,fence):
    current=row(db,task_id)
    if current is None:
        if fence is not None:
            raise PermissionError("execution fence scope mismatch")
        return None
    if (not isinstance(fence,LeaseFence) or fence.task_id!=task_id
            or current["claim_id"]!=fence.claim_id or current["generation"]!=fence.generation
            or current["expires_ms"] is None or current["expires_ms"]<=db.clock_ms()):
        raise PermissionError("execution fence unavailable")
    return current


def renew(db,fence):
    current=require(db,fence.task_id,fence)
    expires=db.clock_ms()+current["seconds"]*1000
    db.execute("UPDATE control_fences SET expires_ms=? WHERE task_id=?",(expires,fence.task_id))
    return expires


def release(db,task_id,claim_id):
    current=row(db,task_id)
    if current is None:
        return
    if current["claim_id"]!=claim_id or claim_id is None:
        raise PermissionError("execution fence unavailable")
    db.execute("UPDATE control_fences SET claim_id=NULL,expires_ms=NULL WHERE task_id=?",(task_id,))
