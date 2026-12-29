"""Opt-in controlled external actions, separate from read-only Agent tools.

Host-installed adapters are trusted. An outbox reservation is committed before
any external call. An ambiguous dispatch is never automatically repeated.
"""
from dataclasses import dataclass, field
import json
from typing import Protocol
from uuid import uuid4

from harness_core.contracts import Field, encode, fingerprint, _name, _version, MAX_ARGUMENT_BYTES
from harness_core.control import _id, _bounded_int


ACTION_STATES=("pending","ready","dispatching","uncertain","succeeded","rejected","cancelled")


class ActionAdapter(Protocol):
    def execute(self, key: str, tenant: str, arguments: dict, *, parent: str | None) -> dict: ...
    def lookup(self, key: str, tenant: str, arguments: dict, *, parent: str | None) -> dict | None: ...


@dataclass(frozen=True)
class ActionSpec:
    plugin_id: str
    version: str
    name: str
    fields: tuple[Field, ...]
    revision: str
    adapter: ActionAdapter = field(repr=False, compare=False)
    risk: str = "high"
    compensates: str | None = None

    def __post_init__(self):
        _name(self.plugin_id); _version(self.version); _name(self.name,tool=True)
        _id(self.revision)
        object.__setattr__(self,"fields",tuple(self.fields))
        if (len(self.fields)>32 or any(not isinstance(f,Field) for f in self.fields)
                or len({f.name for f in self.fields})!=len(self.fields)
                or self.risk not in ("low","medium","high")
                or not callable(getattr(self.adapter,"execute",None))
                or not callable(getattr(self.adapter,"lookup",None))):
            raise ValueError("invalid action contract")
        if self.compensates is not None:
            _name(self.compensates,tool=True)
            if self.compensates==self.name:
                raise ValueError("self-compensation denied")

    @property
    def key(self):
        return f"{self.plugin_id}@{self.version}:{self.name}"

    @property
    def manifest_hash(self):
        return fingerprint(encode({"contract":"action-v1","key":self.key,"revision":self.revision,
            "fields":[f.payload() for f in self.fields],"risk":self.risk,"compensates":self.compensates}))

    def validate(self,args):
        raw=encode(args,MAX_ARGUMENT_BYTES)
        obj=json.loads(raw)
        fields={f.name:f for f in self.fields}
        if set(obj)-fields.keys() or any((f.required and f.name not in obj)
            or (f.name in obj and not f.accepts(obj[f.name])) for f in self.fields):
            raise ValueError("invalid action arguments")
        return raw


@dataclass(frozen=True)
class ActionClaim:
    id: str
    claim_id: str
    key: str
    arguments: dict
    manifest_hash: str
    tenant: str
    parent: str | None


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS action_policies(
        tenant TEXT NOT NULL REFERENCES control_tenants(tenant),
        action_key TEXT NOT NULL, manifest_hash TEXT NOT NULL,
        requester TEXT NOT NULL, reviewer TEXT NOT NULL, worker TEXT NOT NULL,
        max_open INTEGER NOT NULL, lease_seconds INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(tenant,action_key),
        FOREIGN KEY(tenant,requester) REFERENCES control_principals(tenant,actor),
        FOREIGN KEY(tenant,reviewer) REFERENCES control_principals(tenant,actor),
        FOREIGN KEY(tenant,worker) REFERENCES control_principals(tenant,actor))""")
    # The approval intent and transactional outbox are the same durable row.
    # Only a ready row can be dispatched; a claim is never reset to ready.
    db.execute(f"""CREATE TABLE IF NOT EXISTS action_outbox(
        id TEXT PRIMARY KEY, tenant TEXT NOT NULL, requester TEXT NOT NULL,
        reviewer TEXT NOT NULL, worker TEXT NOT NULL, action_key TEXT NOT NULL,
        manifest_hash TEXT NOT NULL, risk TEXT NOT NULL, key_hash TEXT NOT NULL, binding TEXT NOT NULL,
        arguments_json TEXT NOT NULL, parent TEXT REFERENCES action_outbox(id),
        state TEXT NOT NULL CHECK(state IN ('pending','ready','dispatching','uncertain','succeeded','rejected','cancelled')),
        approved INTEGER, claim_id TEXT, deadline_ms BIGINT, receipt_hash TEXT,
        created_ms BIGINT NOT NULL{db.ordinal},
        FOREIGN KEY(tenant,action_key) REFERENCES action_policies(tenant,action_key),
        UNIQUE(tenant,requester,key_hash), UNIQUE(parent))""")
    db.execute("CREATE INDEX IF NOT EXISTS action_outbox_worker ON action_outbox(tenant,worker,state)")
    db.execute("CREATE INDEX IF NOT EXISTS action_outbox_policy ON action_outbox(tenant,action_key,state)")


class ActionService:
    """Trusted Host service. Human callers only get scoped submit/review/read.

    Explicit action policies are independent of read-only plugin/tool grants.
    Every action, even low risk, needs a distinct reviewer. No automatic replay
    after reservation; lookup must be read-only and authoritative.
    """
    def __init__(self,plane,specs):
        self.plane=plane
        self._specs={}
        for spec in specs:
            if not isinstance(spec,ActionSpec) or spec.key in self._specs:
                raise ValueError("invalid action catalog")
            self._specs[spec.key]=spec

    def _spec(self,key):
        if not isinstance(key,str) or key not in self._specs:
            raise ValueError("action unavailable")
        return self._specs[key]

    def configure(self,tenant,key,*,requester,reviewer,worker,max_open=20,lease_seconds=60):
        """Host-only immutable policy; explicit enable/disable is separate."""
        for value in (tenant,requester,reviewer,worker): _id(value)
        if len({requester,reviewer,worker})!=3:
            raise ValueError("separate action participants required")
        _bounded_int(max_open,1,1000);_bounded_int(lease_seconds,3,3600)
        spec=self._spec(key)
        with self.plane._store._tx(require_exclusive=True) as db:
            for role,actor in (("requester",requester),("reviewer",reviewer),("worker",worker)):
                self.plane._role(self.plane._actor(db,tenant,actor),role)
            for row in db.execute("SELECT manifest_hash FROM action_policies WHERE action_key=?",(key,)):
                if row["manifest_hash"]!=spec.manifest_hash:
                    raise ValueError("action manifest mismatch; register a new version")
            old=db.execute("SELECT * FROM action_policies WHERE tenant=? AND action_key=?",(tenant,key)).fetchone()
            values=(spec.manifest_hash,requester,reviewer,worker,max_open,lease_seconds)
            if old:
                if values!=tuple(old[k] for k in ("manifest_hash","requester","reviewer","worker","max_open","lease_seconds")):
                    raise ValueError("action policy immutable; register a new version")
                return
            db.execute("""INSERT INTO action_policies(tenant,action_key,manifest_hash,requester,reviewer,worker,max_open,lease_seconds)
                VALUES(?,?,?,?,?,?,?,?)""",(tenant,key,*values))
            self.plane._event(db,self.plane._host(tenant),"action_policy_configured","allowed",subject=key)

    def set_enabled(self,tenant,key,enabled):
        """Stop new submissions and dispatch. Cannot cancel an external call."""
        if type(enabled) is not bool: raise ValueError("boolean required")
        with self.plane._store._tx(require_exclusive=True) as db:
            if db.execute("UPDATE action_policies SET enabled=? WHERE tenant=? AND action_key=?",
                          (int(enabled),tenant,key)).rowcount!=1:
                raise ValueError("action policy unavailable")
            self.plane._event(db,self.plane._host(tenant),"action_policy_enabled" if enabled else "action_policy_disabled","allowed",subject=key)

    def _policy(self,db,tenant,key):
        row=db.execute("SELECT * FROM action_policies WHERE tenant=? AND action_key=?",(tenant,key)).fetchone()
        if row is None: raise PermissionError("action unavailable")
        spec=self._spec(key)
        if row["manifest_hash"]!=spec.manifest_hash:
            raise ValueError("action manifest mismatch")
        return row

    def _participants(self,db,policy):
        for role in ("requester","reviewer","worker"):
            self.plane._role(self.plane._actor(db,policy["tenant"],policy[role]),role)

    @staticmethod
    def _row(db,tenant,action_id):
        row=db.execute("SELECT * FROM action_outbox WHERE tenant=? AND id=?",(tenant,action_id)).fetchone()
        if row is None: raise PermissionError("action unavailable")
        return row

    @staticmethod
    def _access(row,p,role=None):
        if (role is not None and p.role!=role) or (p.role!="auditor" and row[p.role]!=p.actor):
            raise PermissionError("action unavailable")

    @staticmethod
    def _view(row,*,details=True):
        view={k:row[k] for k in ("id","action_key","state","binding","parent","receipt_hash","risk","manifest_hash")}
        if details: view["arguments"]=json.loads(row["arguments_json"])
        return view

    def _event(self,db,p,event,row):
        self.plane._event(db,p,event,"allowed",subject=row["id"],binding=row["binding"])

    def _submit(self,db,p,idem,key,args,parent):
        self.plane._role(p,"requester")
        if not isinstance(idem,str) or not 1<=len(idem)<=128 or not idem.isascii() or not idem.isprintable():
            raise ValueError("bounded idempotency key required")
        policy=self._policy(db,p.tenant,key)
        if p.actor!=policy["requester"]: raise PermissionError("action unavailable")
        spec=self._spec(key)
        if bool(parent)!=bool(spec.compensates): raise ValueError("compensation requires original action")
        raw=spec.validate(args)
        key_hash=fingerprint(idem)
        binding=fingerprint(encode({"idempotency":key_hash,"key":key,"manifest":spec.manifest_hash,"tenant":p.tenant,
            "requester":p.actor,"reviewer":policy["reviewer"],"worker":policy["worker"],
            "arguments":json.loads(raw),"parent":parent},MAX_ARGUMENT_BYTES+4096))
        prior=db.execute("SELECT * FROM action_outbox WHERE tenant=? AND requester=? AND key_hash=?",
                         (p.tenant,p.actor,key_hash)).fetchone()
        if prior:
            if prior["binding"]!=binding: raise ValueError("idempotency conflict")
            return self._view(prior)
        if not policy["enabled"]: raise PermissionError("action disabled")
        self._participants(db,policy)
        if parent and db.execute("SELECT id FROM action_outbox WHERE parent=?",(parent,)).fetchone():
            raise ValueError("compensation already proposed")
        count=db.execute("""SELECT count(*) AS n FROM action_outbox WHERE tenant=? AND action_key=?
            AND state IN ('pending','ready','dispatching','uncertain')""",(p.tenant,key)).fetchone()["n"]
        if count>=policy["max_open"]: raise ValueError("action capacity exhausted")
        action_id=str(uuid4())
        db.execute("""INSERT INTO action_outbox(id,tenant,requester,reviewer,worker,action_key,manifest_hash,
            risk,key_hash,binding,arguments_json,parent,state,created_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
            (action_id,p.tenant,p.actor,policy["reviewer"],policy["worker"],key,spec.manifest_hash,spec.risk,
             key_hash,binding,raw,parent,db.clock_ms()))
        row=self._row(db,p.tenant,action_id)
        self._event(db,p,"action_proposed",row)
        return self._view(row)

    def submit(self,token,idem,key,args):
        return self.plane._op(token,"action_submit",lambda db,p:self._submit(db,p,idem,key,args,None))

    def compensate(self,token,idem,parent,key):
        def op(db,p):
            original=self._row(db,p.tenant,parent)
            self._access(original,p,"requester")
            spec=self._spec(key)
            if (original["state"]!="succeeded" or original["parent"] is not None or not spec.compensates
                or original["action_key"]!=f"{spec.plugin_id}@{spec.version}:{spec.compensates}"):
                raise ValueError("invalid compensation target")
            # Never let the requester replace the original target arguments.
            return self._submit(db,p,idem,key,json.loads(original["arguments_json"]),parent)
        return self.plane._op(token,"action_compensate",op)

    def get(self,token,action_id):
        def op(db,p):
            row=self._row(db,p.tenant,action_id);self._access(row,p)
            return self._view(row,details=p.role!="auditor")
        return self.plane._op(token,"action_get",op)

    def list(self,token):
        """Bounded newest-first metadata view; no arguments in list."""
        def op(db,p):
            sql="SELECT * FROM action_outbox WHERE tenant=?"
            params=[p.tenant]
            if p.role!="auditor":
                sql+=" AND "+p.role+"=?"
                params.append(p.actor)
            rows=db.execute(sql+" ORDER BY created_ms DESC,id LIMIT 100",tuple(params)).fetchall()
            return [self._view(row,details=False) for row in rows]
        return self.plane._op(token,"action_list",op)

    def review(self,token,action_id,binding,approve):
        if type(approve) is not bool: raise ValueError("boolean decision required")
        def op(db,p):
            row=self._row(db,p.tenant,action_id);self._access(row,p,"reviewer")
            if row["binding"]!=binding: raise ValueError("approval binding mismatch")
            if row["approved"] is not None:
                if row["approved"]!=int(approve): raise ValueError("decision conflict")
                return self._view(row)
            policy=self._policy(db,p.tenant,row["action_key"])
            if approve:
                if not policy["enabled"]: raise PermissionError("action disabled")
                self._participants(db,policy)
            if row["state"]!="pending": raise ValueError("action not pending")
            db.execute("UPDATE action_outbox SET approved=?,state=? WHERE id=?",
                       (int(approve),"ready" if approve else "rejected",action_id))
            self._event(db,p,"action_approved" if approve else "action_rejected",row)
            return self._view(self._row(db,p.tenant,action_id))
        return self.plane._op(token,"action_review",op)

    def cancel(self,token,action_id):
        """Request participants can cancel only before dispatch reservation."""
        def op(db,p):
            row=self._row(db,p.tenant,action_id)
            if p.role not in ("requester","reviewer"):
                raise PermissionError("action unavailable")
            self._access(row,p)
            if row["state"]=="cancelled":
                return self._view(row)
            if row["state"] not in ("pending","ready"):
                raise ValueError("cannot cancel reserved or terminal action")
            db.execute("UPDATE action_outbox SET state='cancelled' WHERE id=?",(action_id,))
            self._event(db,p,"action_cancelled",row)
            return self._view(self._row(db,p.tenant,action_id))
        return self.plane._op(token,"action_cancel",op)

    def claim(self,token):
        def op(db,p):
            self.plane._role(p,"worker")
            now=db.clock_ms()
            expired=db.execute("""SELECT * FROM action_outbox WHERE tenant=? AND worker=?
                AND state='dispatching' AND deadline_ms<=? ORDER BY deadline_ms,id LIMIT 64""",(p.tenant,p.actor,now)).fetchall()
            for row in expired:
                db.execute("UPDATE action_outbox SET state='uncertain' WHERE id=?",(row["id"],))
                self._event(db,p,"action_claim_expired",row)
            rows=db.execute(f"""SELECT o.* FROM action_outbox o JOIN action_policies a
                ON o.tenant=a.tenant AND o.action_key=a.action_key
                WHERE o.tenant=? AND o.worker=? AND o.state='ready' AND a.enabled=1
                ORDER BY o.created_ms,o.id LIMIT 64""",(p.tenant,p.actor)).fetchall()
            for row in rows:
                try:
                    policy=self._policy(db,p.tenant,row["action_key"])
                    self._participants(db,policy)
                except (PermissionError,ValueError):
                    continue  # fail closed; Host may disable/drain mismatched policy
                if row["manifest_hash"]!=policy["manifest_hash"] or row["approved"]!=1:
                    continue
                claim_id=str(uuid4())
                db.execute("UPDATE action_outbox SET state='dispatching',claim_id=?,deadline_ms=? WHERE id=?",
                           (claim_id,now+1000*policy["lease_seconds"],row["id"]))
                self._event(db,p,"action_reserved",row)
                return ActionClaim(row["id"],claim_id,row["action_key"],json.loads(row["arguments_json"]),row["manifest_hash"],row["tenant"],row["parent"])
            return None
        return self.plane._op(token,"action_claim",op)

    @staticmethod
    def _receipt(receipt):
        if receipt is None: return None
        if not receipt: raise ValueError("nonempty receipt required")
        return fingerprint(encode(receipt,MAX_ARGUMENT_BYTES))

    def settle(self,token,claim,receipt):
        if not isinstance(claim,ActionClaim): raise ValueError("action claim required")
        digest=self._receipt(receipt)
        def op(db,p):
            row=self._row(db,p.tenant,claim.id);self._access(row,p,"worker")
            if (row["state"]!="dispatching" or row["claim_id"]!=claim.claim_id
                or row["manifest_hash"]!=claim.manifest_hash or row["deadline_ms"]<=db.clock_ms()):
                raise PermissionError("action claim unavailable")
            self._policy(db,p.tenant,row["action_key"])
            db.execute("UPDATE action_outbox SET state=?,receipt_hash=? WHERE id=?",
                       ("succeeded" if digest else "uncertain",digest,row["id"]))
            self._event(db,p,"action_succeeded" if digest else "action_uncertain",row)
            return self._view(self._row(db,p.tenant,claim.id))
        return self.plane._op(token,"action_settle",op)

    def _preflight(self,token,claim):
        def op(db,p):
            row=self._row(db,p.tenant,claim.id);self._access(row,p,"worker")
            policy=self._policy(db,p.tenant,row["action_key"])
            if (row["state"]!="dispatching" or row["claim_id"]!=claim.claim_id
                or row["manifest_hash"]!=claim.manifest_hash or not policy["enabled"]
                or row["deadline_ms"]<=db.clock_ms()):
                raise PermissionError("action dispatch unavailable")
            self._participants(db,policy)
        self.plane._op(token,"action_preflight",op)

    def run_once(self,token):
        claim=self.claim(token)
        if claim is None: return False
        try:
            self._preflight(token,claim)
            spec=self._spec(claim.key)
            if spec.manifest_hash!=claim.manifest_hash: raise ValueError("manifest mismatch")
            # No DB transaction is open during adapter invocation. The stable
            # external idempotency key is the durable action ID.
            # Call exactly once by this dispatcher; even a timeout may apply.
            receipt=spec.adapter.execute(claim.id,claim.tenant,claim.arguments,parent=claim.parent)
            self._receipt(receipt)
        except Exception:
            receipt=None
        self.settle(token,claim,receipt)
        return True

    def reconcile(self,tenant,action_id,*,confirmed_stopped):
        """Host-only read-only lookup, never issue the original write again.

        A missing/unknown receipt remains uncertain indefinitely. A trusted Host
        must isolate the previous worker before this operation; an expired lease
        alone does not stop a remote request. No inference from negative lookup.
        """
        if confirmed_stopped is not True: raise ValueError("confirm old dispatcher stopped")
        with self.plane._store._tx(require_exclusive=True) as db:
            row=self._row(db,tenant,action_id)
            if row["state"]=="succeeded": return self._view(row)
            if row["state"]=="dispatching" and row["deadline_ms"]<=db.clock_ms():
                db.execute("UPDATE action_outbox SET state='uncertain' WHERE id=?",(action_id,))
            elif row["state"]!="uncertain": raise ValueError("action not uncertain")
            spec=self._spec(row["action_key"])
            if spec.manifest_hash!=row["manifest_hash"]: raise ValueError("action manifest mismatch")
            args=json.loads(row["arguments_json"]);claim_id=row["claim_id"];parent=row["parent"]
        try:
            digest=self._receipt(spec.adapter.lookup(action_id,tenant,args,parent=parent))
        except Exception:
            digest=None
        with self.plane._store._tx(require_exclusive=True) as db:
            row=self._row(db,tenant,action_id)
            if row["state"]=="succeeded": return self._view(row)
            if row["state"]!="uncertain" or row["claim_id"]!=claim_id:
                raise ValueError("action reconciliation conflict")
            if digest:
                db.execute("UPDATE action_outbox SET state='succeeded',receipt_hash=? WHERE id=?",(digest,action_id))
            self._event(db,self.plane._host(tenant),"action_reconciled" if digest else "action_still_uncertain",row)
            return self._view(self._row(db,tenant,action_id))
