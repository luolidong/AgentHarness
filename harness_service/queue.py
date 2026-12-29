"""Durable relational queue, sharing the control-plane transaction.

Legacy claims require confirmed stopped-worker recovery. Opt-in Structured
Agent tasks use persistent, expiring execution fences and bounded recovery.
Worker credentials and Python APIs remain trusted.
"""
from dataclasses import dataclass, asdict
import json
import re
from typing import Protocol
from uuid import uuid4

from harness_core.contracts import ApprovalRequest, encode, fingerprint
from harness_core.control import _id, _bounded_int
from harness_core.execution import ExecutionLedger, RunPolicy
from harness_core import fencing

STATES = ("ready", "claimed", "parked", "blocked", "done")
CLAIM_SCAN_LIMIT = 64
TASK_STATES = ("created","running","waiting_approval","failed","succeeded","cancelled")
ATTEMPT_STATES = ("reserved","succeeded","failed","overrun")
BLOCK_REASONS = ("authorization","state_conflict","worker_error","task_failed","lease_recovery_limit","recovered")


@dataclass(frozen=True)
class ServiceProfile:
    name: str
    policy: RunPolicy
    worker: str
    reviewer: str
    tenants: tuple[str, ...]
    lease: fencing.LeasePolicy | None = None

    def __post_init__(self):
        for value in (self.name, self.worker, self.reviewer):
            _id(value)
        if not isinstance(self.policy, RunPolicy) or isinstance(self.tenants, str):
            raise ValueError("invalid service profile")
        tenants = tuple(self.tenants)
        if not tenants or len(set(tenants)) != len(tenants):
            raise ValueError("explicit unique profile tenants required")
        for tenant in tenants:
            _id(tenant)
        object.__setattr__(self, "tenants", tenants)
        if self.lease is not None and (not isinstance(self.lease,fencing.LeasePolicy)
                                      or self.policy.adapter not in {"structured","deep-agents-relational"}):
            raise ValueError("automatic recovery requires a verified fenced adapter")
        if self.policy.adapter=="deep-agents-relational" and self.lease is None:
            raise ValueError("relational graph adapter requires a lease")


@dataclass(frozen=True)
class JobClaim:
    task_id: str
    claim_id: str
    action: str
    policy: RunPolicy
    fence: fencing.LeaseFence | None = None
    lease_seconds: int | None = None


class QueueRepository(Protocol):
    """Worker-facing storage port. Other implementations must preserve atomic
    task/queue transitions and H1/H2 checks; SQLite and PostgreSQL are supported.
    """
    def session(self, token, claim=None): ...
    def claim(self, token) -> JobClaim | None: ...
    def heartbeat(self, token, claim: JobClaim): ...
    def reviewed(self, token, claim: JobClaim): ...
    def settle(self, token, claim: JobClaim, *, pending=None, error=False): ...


class RelationalTaskQueue:
    def __init__(self, plane, profiles):
        self.plane = plane
        self.profiles = {}
        for profile in profiles:
            if not isinstance(profile, ServiceProfile) or profile.name in self.profiles:
                raise ValueError("invalid/duplicate service profile")
            self.profiles[profile.name] = profile
        with plane._store._tx(require_exclusive=True) as db:
            db.execute(f"""CREATE TABLE IF NOT EXISTS service_jobs(
                task_id TEXT PRIMARY KEY REFERENCES control_assignments(task_id),
                tenant TEXT NOT NULL, requester TEXT NOT NULL, key_hash TEXT NOT NULL,
                request_hash TEXT NOT NULL, profile TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('ready','claimed','parked','blocked','done')),
                action TEXT NOT NULL CHECK(action IN ('start','retry','resume','inspect')),
                claim_id TEXT, claimed_at TEXT, pending_call_id TEXT, reason TEXT,
                created_at TEXT NOT NULL DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)){db.ordinal},
                UNIQUE(tenant,requester,key_hash))""")
            db.execute("CREATE INDEX IF NOT EXISTS service_ready ON service_jobs(tenant,state)")
            db.execute("CREATE INDEX IF NOT EXISTS control_assignment_worker ON control_assignments(tenant,worker,task_id)")
            db.execute("CREATE INDEX IF NOT EXISTS service_state ON service_jobs(state)")
            db.execute("""CREATE TABLE IF NOT EXISTS service_admission(
                id INTEGER PRIMARY KEY CHECK(id=1),
                max_claimed INTEGER NOT NULL CHECK(max_claimed BETWEEN 0 AND 10000))""")
            db.execute("INSERT INTO service_admission VALUES(1,0) ON CONFLICT(id) DO NOTHING")
            db.execute("""CREATE TABLE IF NOT EXISTS service_tenant_admission(
                tenant TEXT PRIMARY KEY REFERENCES control_tenants(tenant),
                max_claimed INTEGER NOT NULL CHECK(max_claimed BETWEEN 0 AND 10000))""")
            if db.order_column!="rowid":
                db.execute(f"CREATE INDEX IF NOT EXISTS service_ready_order ON service_jobs(tenant,state,{db.order_column})")

    def configure_admission(self, max_claimed, *, tenant=None):
        """Host-only durable claim limit; zero means unlimited, lowering drains."""
        _bounded_int(max_claimed,0,10000)
        with self.plane._store._tx(require_exclusive=True) as db:
            if tenant is None:
                db.execute("UPDATE service_admission SET max_claimed=? WHERE id=1",(max_claimed,))
                self.plane._event(db,None,"service_global_admission_config","allowed")
            else:
                _id(tenant)
                if not db.execute("SELECT 1 FROM control_tenants WHERE tenant=?",(tenant,)).fetchone():
                    raise ValueError("unknown tenant")
                db.execute("""INSERT INTO service_tenant_admission VALUES(?,?)
                    ON CONFLICT(tenant) DO UPDATE SET max_claimed=excluded.max_claimed""",(tenant,max_claimed))
                self.plane._event(db,self.plane._host(tenant),"service_tenant_admission_config","allowed")
        return {"scope":"global" if tenant is None else "tenant","max_claimed":max_claimed}

    @staticmethod
    def _tenant_limit(db,tenant):
        row=db.execute("SELECT max_claimed FROM service_tenant_admission WHERE tenant=?",(tenant,)).fetchone()
        return row["max_claimed"] if row else 0

    @staticmethod
    def _global_capacity(db):
        # Configuration is stable under the schema lock. Only increases need
        # the singleton row lock; concurrent decreases can only overcount.
        limit=db.execute("SELECT max_claimed FROM service_admission WHERE id=1").fetchone()["max_claimed"]
        if not limit:
            return True
        db.execute("SELECT id FROM service_admission WHERE id=1"+db.for_update).fetchone()
        count=db.execute("SELECT count(*) AS n FROM service_jobs WHERE state='claimed'").fetchone()["n"]
        return count<limit

    def session(self, token, claim=None):
        if claim is not None and not isinstance(claim,JobClaim):
            raise ValueError("invalid job claim")
        return self.plane.session(token,fence=claim.fence if claim is not None else None)

    @staticmethod
    def _job(db, task_id):
        row = db.execute("SELECT * FROM service_jobs WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise PermissionError("service task unavailable")
        return row

    @staticmethod
    def _view(db, task, job):
        lease=fencing.row(db,task.id)
        return {"id":task.id, "plugin_id":task.plugin_id,"version":task.version,
                "goal":task.goal,"status":task.status,"answer":task.answer,
                "calls_used":task.calls_used,"max_calls":task.max_calls,
                "queue":job["state"],"profile":job["profile"],"reason":job["reason"],
                "lease":{k:lease[k] for k in ("seconds","generation","expires_ms","recoveries","max_recoveries")}
                        if lease is not None else None}

    def _task(self, token, task_id, action, role, fn, *, claim=None):
        runtime = self.session(token,claim)
        def op(db, p, task, assignment):
            job = self._job(db, task.id)
            return fn(db, p, task, assignment, job)
        return runtime._task_op(action, task_id, role, op)

    def submit(self, token, key, spec):
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", key):
            raise ValueError("valid idempotency key required")
        required = {"profile","plugin_id","version","goal","context","skill","allowed_tools","max_calls"}
        if not isinstance(spec, dict) or set(spec) != required:
            raise ValueError("invalid task submission fields")
        if not all(isinstance(spec[k], str) for k in ("profile","plugin_id","version","goal","skill")):
            raise ValueError("invalid task field types")
        if not isinstance(spec["context"], dict) or not isinstance(spec["allowed_tools"],list) or not all(isinstance(x,str) for x in spec["allowed_tools"]):
            raise ValueError("invalid task context or tool list")
        body_hash = fingerprint(encode(spec))
        key_hash = fingerprint(key)
        runtime = self.session(token)
        def op(db, p):
            self.plane._role(p,"requester")
            old = db.execute("SELECT * FROM service_jobs WHERE tenant=? AND requester=? AND key_hash=?",
                             (p.tenant,p.actor,key_hash)).fetchone()
            if old:
                if old["request_hash"] != body_hash:
                    raise ValueError("idempotency conflict")
                task,_ = self.plane._access(db,p,old["task_id"])
                return self._view(db,task,old)
            profile = self.profiles.get(spec["profile"])
            if profile is None or p.tenant not in profile.tenants:
                raise PermissionError("profile unavailable")
            data = {k:v for k,v in spec.items() if k != "profile"}
            task = runtime.create_task(worker=profile.worker,reviewer=profile.reviewer,**data)
            # Trusted host pins policy at submission, not from client options.
            ExecutionLedger._pin(db,task,profile.policy,allow_create=True)
            db.execute("""INSERT INTO service_jobs(task_id,tenant,requester,key_hash,request_hash,profile,state,action)
                VALUES(?,?,?,?,?,?,'ready','start')""",
                (task.id,p.tenant,p.actor,key_hash,body_hash,profile.name))
            if profile.lease is not None:
                fencing.enroll(db,task.id,profile.lease)
            self.plane._event(db,p,"service_enqueued","allowed",task.id)
            return self._view(db,task,self._job(db,task.id))
        return runtime._op("service_submit",op)

    def get(self, token, task_id):
        return self._task(token,task_id,"service_read",None,
                          lambda db,p,task,a,job:self._view(db,task,job))

    def list(self, token, *, limit=50):
        _bounded_int(limit,1,100)
        def op(db,p):
            rows=db.execute(f"SELECT task_id FROM service_jobs WHERE tenant=? ORDER BY {db.order_column} DESC",(p.tenant,))
            result=[]
            for row in rows:
                try:
                    task,_=self.plane._access(db,p,row["task_id"])
                except PermissionError:
                    continue
                result.append(self._view(db,task,self._job(db,task.id)))
                if len(result)>=limit:
                    break
            return result
        return self.session(token)._op("service_list",op)

    def pending(self, token, task_id):
        runtime=self.session(token)
        def op(db,p,task,a,job):
            if job["state"]!="parked" or task.status!="waiting_approval":
                raise RuntimeError("task not parked for review")
            req=runtime.pending_request(task.id,job["pending_call_id"])
            return {**asdict(req),"binding":req.binding}
        return self._task(token,task_id,"service_pending","reviewer",op)

    def review(self, token, task_id, call_id, binding, approve):
        if not isinstance(call_id,str) or not isinstance(binding,str) or type(approve) is not bool:
            raise ValueError("invalid review")
        runtime=self.session(token)
        def op(db,p,task,a,job):
            if job["state"]!="parked" or task.status!="waiting_approval":
                raise RuntimeError("task not parked for review")
            if job["pending_call_id"]!=call_id:
                raise PermissionError("proposal mismatch")
            req=runtime.pending_request(task.id,call_id)
            if req.binding!=binding:
                raise PermissionError("proposal mismatch")
            runtime.record_decision(req,approve=approve)
            db.execute("UPDATE service_jobs SET state='ready',action='resume',reason=NULL WHERE task_id=?",(task.id,))
            return self._view(db,task,self._job(db,task.id))
        return self._task(token,task_id,"service_review","reviewer",op)

    def result(self, token, task_id, call_id):
        runtime=self.session(token)
        return self._task(token,task_id,"service_result",None,
                          lambda db,p,task,a,job:runtime.get_result(task.id,call_id))

    def execution(self, token, task_id):
        runtime=self.session(token)
        return self._task(token,task_id,"service_execution",None,
                          lambda db,p,task,a,job:ExecutionLedger(runtime).snapshot(task.id))

    def metrics(self, token):
        def op(db,p):
            self.plane._role(p,"auditor")
            counts={s:0 for s in STATES}
            for row in db.execute("SELECT state,count(*) AS n FROM service_jobs WHERE tenant=? GROUP BY state",(p.tenant,)):
                counts[row["state"]]=row["n"]
            return counts
        return self.session(token)._op("service_metrics",op)

    def operations(self, token):
        """Durable tenant-wide operations snapshot; same auditor boundary as metrics."""
        def op(db,p):
            self.plane._role(p,"auditor")
            now=db.clock_ms()
            def grouped(sql,keys):
                result={key:0 for key in keys}
                result["other"]=0
                for row in db.execute(sql,(p.tenant,)):
                    key=row["category"]
                    result[key if key in keys else "other"]+=int(row["n"])
                return result
            queue={s:0 for s in STATES}
            for row in db.execute("SELECT state,count(*) AS n FROM service_jobs WHERE tenant=? GROUP BY state",(p.tenant,)):
                queue[row["state"]]=int(row["n"])
            tasks=grouped("""SELECT t.status AS category,count(*) AS n FROM service_jobs j
                JOIN harness_tasks t ON t.id=j.task_id WHERE j.tenant=? GROUP BY t.status""",TASK_STATES)
            blocked=grouped("""SELECT reason AS category,count(*) AS n FROM service_jobs
                WHERE tenant=? AND state='blocked' GROUP BY reason""",BLOCK_REASONS)
            leases=db.execute("""SELECT
                count(f.task_id) AS enrolled,
                coalesce(sum(CASE WHEN j.state='claimed' AND f.expires_ms>? THEN 1 ELSE 0 END),0) AS active_claims,
                coalesce(sum(CASE WHEN j.state='claimed' AND f.expires_ms<=? THEN 1 ELSE 0 END),0) AS expired_claims,
                coalesce(sum(CASE WHEN j.state='claimed' AND f.task_id IS NULL THEN 1 ELSE 0 END),0) AS unleased_claims,
                coalesce(sum(CASE WHEN j.state='claimed' AND f.task_id IS NOT NULL AND f.expires_ms IS NULL THEN 1 ELSE 0 END),0) AS missing_fence_claims,
                coalesce(sum(f.recoveries),0) AS recoveries
                FROM service_jobs j LEFT JOIN control_fences f ON f.task_id=j.task_id WHERE j.tenant=?""",
                (now,now,p.tenant)).fetchone()
            attempts=grouped("""SELECT e.status AS category,count(*) AS n FROM service_jobs j
                JOIN execution_attempts e ON e.task_id=j.task_id WHERE j.tenant=? GROUP BY e.status""",ATTEMPT_STATES)
            latency=db.execute("""SELECT count(e.latency_ms) AS n,sum(e.latency_ms) AS total,
                min(e.latency_ms) AS low,max(e.latency_ms) AS high FROM service_jobs j
                JOIN execution_attempts e ON e.task_id=j.task_id WHERE j.tenant=?""",(p.tenant,)).fetchone()
            n=int(latency["n"])
            usage=db.execute("""SELECT count(*) AS attempts,
                coalesce(sum(CASE WHEN e.reported_input IS NOT NULL AND e.reported_output IS NOT NULL THEN 1 ELSE 0 END),0) AS reported_attempts,
                coalesce(sum(e.reported_input),0) AS reported_input_tokens,
                coalesce(sum(e.reported_output),0) AS reported_output_tokens,
                coalesce(sum(e.reserved_input),0) AS reserved_input_tokens,
                coalesce(sum(e.reserved_output),0) AS reserved_output_tokens,
                coalesce(sum(e.reserved_cost),0) AS reserved_cost_micros,
                coalesce(sum(e.reported_cost),0) AS reported_cost_micros
                FROM service_jobs j JOIN execution_attempts e ON e.task_id=j.task_id WHERE j.tenant=?""",(p.tenant,)).fetchone()
            usage={k:int(v) for k,v in dict(usage).items()}
            usage["unreported_attempts"]=usage["attempts"]-usage["reported_attempts"]
            from harness_core.actions import ACTION_STATES
            actions=grouped("SELECT state AS category,count(*) AS n FROM action_outbox WHERE tenant=? GROUP BY state",ACTION_STATES)
            return {"observed_at_ms":now,"queue":queue,"tasks":tasks,"blocked_reasons":blocked,
                    "leases":{k:int(v) for k,v in dict(leases).items()},
                    "admission":{"max_claimed":self._tenant_limit(db,p.tenant)},
                    "model_attempts":attempts,"model_usage":usage,"actions":actions,
                    "model_latency_ms":{"count":n,"sum":int(latency["total"] or 0),
                        "min":int(latency["low"]) if n else None,"max":int(latency["high"]) if n else None}}
        return self.session(token)._op("service_operations",op)

    def cancel(self, token, task_id):
        runtime=self.session(token)
        def op(db,p,task,a,job):
            if job["state"]=="claimed":
                raise PermissionError("claimed task cannot be cancelled")
            runtime.cancel_task(task.id)
            db.execute("UPDATE service_jobs SET state='done',reason=NULL,pending_call_id=NULL WHERE task_id=?",(task.id,))
            return self._view(db,runtime.get_task(task.id),self._job(db,task.id))
        return self._task(token,task_id,"service_cancel","requester",op)

    def retry(self, token, task_id):
        def op(db,p,task,a,job):
            if job["state"]!="blocked" or task.status not in {"created","failed","waiting_approval"}:
                raise RuntimeError("task is not retryable")
            action={"created":"start","failed":"retry","waiting_approval":"inspect"}[task.status]
            db.execute("UPDATE service_jobs SET state='ready',action=?,reason=NULL,pending_call_id=NULL WHERE task_id=?",(action,task.id))
            return self._view(db,task,self._job(db,task.id))
        return self._task(token,task_id,"service_retry","requester",op)

    @staticmethod
    def _policy(db,task):
        return RunPolicy(**json.loads(ExecutionLedger._row(db,task.id)["policy"]))

    def _recover_expired(self,db,p):
        # Bounded sweep, restricted to this authenticated worker's assignments.
        # The tenant transaction lock prevents concurrent state mutations and takeovers.
        rows=db.execute(f"""SELECT j.* FROM service_jobs j JOIN control_fences f ON j.task_id=f.task_id
            JOIN control_assignments a ON j.task_id=a.task_id
            WHERE j.state='claimed' AND a.tenant=? AND a.worker=? AND f.expires_ms<=?
            ORDER BY j.{db.order_column} LIMIT 100""",(p.tenant,p.actor,db.clock_ms())).fetchall()
        for job in rows:
            task=self.plane._runtime.get_task(job["task_id"])
            lease=fencing.row(db,task.id)
            if lease["claim_id"]!=job["claim_id"]:
                raise RuntimeError("queue and execution fence disagree")
            if self._policy(db,task).adapter not in {"structured","deep-agents-relational"}:
                raise RuntimeError("automatic recovery adapter not supported")
            # Invalidate the previous execution fence *before* any state change.
            # This happens under the same lock and commits atomically.
            fencing.release(db,task.id,job["claim_id"])
            if task.status=="running":
                self.plane._runtime.finish(task.id,"failed")
                task=self.plane._runtime.get_task(task.id)
            if task.status in {"succeeded","cancelled"}:
                state,action,reason="done",job["action"],None
            elif task.status in {"created","failed","waiting_approval"}:
                action={"created":"start","failed":"retry","waiting_approval":"inspect"}[task.status]
                if lease["recoveries"]>=lease["max_recoveries"]:
                    state,reason="blocked","lease_recovery_limit"
                else:
                    try:
                        _,assignment=self.plane._access(db,p,task.id,"worker")
                        self.plane._participants(db,assignment,task)
                    except PermissionError:
                        state,reason="blocked","authorization"
                    else:
                        state,reason="ready","lease_expired"
                        db.execute("UPDATE control_fences SET recoveries=recoveries+1 WHERE task_id=?",(task.id,))
            else:
                state,action,reason="blocked",job["action"],"state_conflict"
            db.execute("""UPDATE service_jobs SET state=?,action=?,reason=?,claim_id=NULL,claimed_at=NULL,
                pending_call_id=NULL WHERE task_id=?""",(state,action,reason,task.id))
            self.plane._event(db,p,"service_lease_expired","allowed",task.id,subject=state)

    def claim(self, token):
        def op(db,p):
            self.plane._role(p,"worker")
            self._recover_expired(db,p)
            limit=self._tenant_limit(db,p.tenant)
            if limit and db.execute("SELECT count(*) AS n FROM service_jobs WHERE tenant=? AND state='claimed'",
                                    (p.tenant,)).fetchone()["n"]>=limit:
                return None
            rows=db.execute(f"""SELECT j.* FROM service_jobs j JOIN control_assignments a ON j.task_id=a.task_id
                WHERE j.state='ready' AND j.tenant=? AND a.tenant=? AND a.worker=?
                ORDER BY j.{db.order_column} LIMIT ?""",(p.tenant,p.tenant,p.actor,CLAIM_SCAN_LIMIT)).fetchall()
            for job in rows:
                try:
                    task,a=self.plane._access(db,p,job["task_id"],"worker")
                    self.plane._participants(db,a,task)
                except PermissionError:
                    # Persist an authorization block, without revealing identity details.
                    db.execute("UPDATE service_jobs SET state='blocked',reason='authorization' WHERE task_id=?",(job["task_id"],))
                    continue
                expected={"start":"created","retry":"failed","resume":"waiting_approval","inspect":"waiting_approval"}[job["action"]]
                if task.status!=expected:
                    db.execute("UPDATE service_jobs SET state='blocked',reason='state_conflict' WHERE task_id=?",(task.id,))
                    continue
                if not self._global_capacity(db):
                    return None
                claim_id=str(uuid4())
                fence,seconds=fencing.acquire(db,task.id,claim_id)
                claim=JobClaim(task.id,claim_id,job["action"],self._policy(db,task),fence,seconds)
                db.execute("""UPDATE service_jobs SET state='claimed',claim_id=?,claimed_at=CAST(CURRENT_TIMESTAMP AS TEXT),
                    reason=NULL WHERE task_id=? AND state='ready'""",(claim.claim_id,task.id))
                self.plane._event(db,p,"service_claimed","allowed",task.id)
                return claim
            return None
        return self.session(token)._op("service_claim",op)

    @staticmethod
    def _check_claim(job,claim):
        if not isinstance(claim,JobClaim) or job["state"]!="claimed" or job["claim_id"]!=claim.claim_id or job["action"]!=claim.action:
            raise PermissionError("job claim unavailable")

    def heartbeat(self, token, claim):
        if not isinstance(claim,JobClaim) or claim.fence is None:
            raise ValueError("heartbeat requires a leased claim")
        def op(db,p,task,a,job):
            self._check_claim(job,claim)
            self.plane._participants(db,a,task)
            return fencing.renew(db,claim.fence)
        return self._task(token,claim.task_id,"service_heartbeat","worker",op,claim=claim)

    def reviewed(self, token, claim):
        runtime=self.session(token,claim)
        def op(db,p,task,a,job):
            self._check_claim(job,claim)
            if job["action"]!="resume" or task.status!="waiting_approval":
                raise PermissionError("job is not an approved resume")
            req,row=runtime._proposal(db,task,job["pending_call_id"])
            if row["approved"] is None:
                raise PermissionError("review required")
            runtime.check_review(req,approve=bool(row["approved"]))
            return req,bool(row["approved"])
        return self._task(token,claim.task_id,"service_reviewed","worker",op,claim=claim)

    def settle(self, token, claim, *, pending=None, error=False):
        runtime=self.session(token,claim)
        def op(db,p,task,a,job):
            self._check_claim(job,claim)
            action=job["action"]
            call_id=None
            reason=None
            if task.status=="running":
                # Do not release a still-running job during settlement.
                # Lease expiry is handled only by the scheduler's fenced sweep.
                raise RuntimeError("running claim requires fenced or confirmed Host recovery")
            if task.status in ("succeeded","cancelled"):
                state="done"
            elif task.status=="waiting_approval" and not error:
                if not isinstance(pending,ApprovalRequest):
                    raise ValueError("exact pending request required")
                req,row=runtime._proposal(db,task,pending.call_id)
                if req!=pending:
                    raise PermissionError("pending proposal mismatch")
                call_id=req.call_id
                state="parked" if row["approved"] is None else "ready"
                action="resume"
            else:
                state="blocked"
                reason="worker_error" if error else "task_failed"
            fencing.release(db,task.id,job["claim_id"])
            db.execute("""UPDATE service_jobs SET state=?,action=?,pending_call_id=?,reason=?,claim_id=NULL,
                claimed_at=NULL WHERE task_id=?""",(state,action,call_id,reason,task.id))
            return self._view(db,task,self._job(db,task.id))
        return self._task(token,claim.task_id,"service_settle","worker",op,claim=claim)

    def recover_claim(self, tenant, task_id, *, confirmed_stopped):
        """Trusted deployment operation only: no TTL takeover or public endpoint."""
        if confirmed_stopped is not True:
            raise ValueError("confirm old worker process stopped")
        _id(tenant)
        with self.plane._store._tx(require_exclusive=True) as db:
            job=self._job(db,task_id)
            if job["tenant"]!=tenant or job["state"]!="claimed":
                raise PermissionError("claim unavailable")
            task=self.plane._runtime.get_task(task_id)
            if task.status=="running":
                self.plane.recover_task(tenant,task_id,confirmed_stopped=True)
                task=self.plane._runtime.get_task(task_id)
            if task.status in {"succeeded","cancelled"}:
                state,action,reason="done",job["action"],None
            elif task.status=="created":
                state,action,reason="ready","start",None
            elif task.status=="waiting_approval":
                # Reinspect exact checkpoint on next worker; don't guess pending ID.
                state,action,reason="ready","inspect",None
            else:
                state,action,reason="blocked","retry","recovered"
            fencing.release(db,task.id,job["claim_id"])
            db.execute("""UPDATE service_jobs SET state=?,action=?,reason=?,claim_id=NULL,claimed_at=NULL,
                pending_call_id=NULL WHERE task_id=?""",(state,action,reason,task.id))
            self.plane._event(db,self.plane._host(tenant),"service_recovered","allowed",task.id)
            return self._view(db,task,self._job(db,task.id))


# Backward-compatible import for existing SQLite deployments.
SQLiteTaskQueue = RelationalTaskQueue
