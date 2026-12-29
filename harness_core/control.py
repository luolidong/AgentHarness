"""H1 managed control plane.

The deployment host provisions identities and owns the database, registry and model.
Clients receive only opaque bearer credentials and the scoped session API.
No business-specific policy; all authorization and durable tool execution share
a relational transaction. This is not a process or hostile-code sandbox.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import re
import secrets
from threading import local
import time

from harness_core.contracts import ApprovalRequest, encode
from harness_core.runtime import HarnessRuntime
from harness_core.store import RelationalTaskStore
from harness_core.storage import SQLiteBackend
from harness_core import fencing, checkpoints

CONTROL_STORAGE_VERSION = 7

ROLES = {"requester", "worker", "reviewer", "auditor"}


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value):
        raise ValueError("invalid identifier")
    return value


def _bounded_int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid resource limit")
    return value


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _ManagedStore(RelationalTaskStore):
    """Nested operations reuse one transaction and authorization snapshot."""
    def __init__(self, backend, *, initialize, upgrade):
        self._local = local()
        self._backend = backend
        self.path = backend.path
        with backend.transaction(initialize=initialize) as db:
            tables=db.tables()
            if "control_mode" not in tables:
                if not initialize:
                    raise ValueError("bootstrap managed storage first")
                if tables:
                    raise ValueError("use a new database/schema; legacy storage cannot be silently converted")
                db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=7))")
                db.execute("INSERT INTO control_mode VALUES(7)")
            else:
                version = db.execute("SELECT version FROM control_mode").fetchone()
                if version is None or version["version"] not in (1,2,3,4,5,6,7):
                    raise ValueError("unknown control database version")
                if version["version"]!=CONTROL_STORAGE_VERSION:
                    if not upgrade:
                        raise ValueError("offline managed storage upgrade required")
                    # Offline additive upgrade. Old binaries must be stopped
                    # before opening v7; they reject this marker on restart.
                    db.execute("CREATE TABLE control_mode_v7(version INTEGER PRIMARY KEY CHECK(version=7))")
                    db.execute("INSERT INTO control_mode_v7 VALUES(7)")
                    db.execute("DROP TABLE control_mode")
                    db.execute("ALTER TABLE control_mode_v7 RENAME TO control_mode")
            self._create_schema(db)

    @contextmanager
    def _tx(self, *, partitioned=False, require_exclusive=False):
        current = getattr(self._local, "db", None)
        if current is not None:
            if require_exclusive and current.partitioned:
                raise PermissionError("Host transaction requires exclusive storage lock")
            yield current
            return
        with self._backend.transaction(partitioned=partitioned) as db:
            self._local.db = db
            try:
                yield db
            finally:
                del self._local.db


@dataclass(frozen=True)
class _Principal:
    tenant: str
    actor: str
    role: str
    grants: tuple


class ControlPlane:
    """Trusted-host provisioning and a factory for scoped authenticated sessions."""
    def __init__(self, registry, path=None, *, backend=None, initialize=None, upgrade=False, identity_verifier=None):
        if (path is None) == (backend is None):
            raise ValueError("select exactly one storage path or backend")
        if backend is None:
            backend=SQLiteBackend(path)
        if initialize is None:
            initialize=isinstance(backend,SQLiteBackend)  # compatibility with existing local API
        if type(initialize) is not bool or type(upgrade) is not bool:
            raise ValueError("initialize and upgrade must be boolean")
        self._registry = registry
        self._identity_verifier=identity_verifier
        self._store = _ManagedStore(backend,initialize=initialize,upgrade=upgrade)
        self._runtime = HarnessRuntime(registry, self._store)
        self.path = self._store.path
        with self._store._tx(require_exclusive=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS control_tenants(
                tenant TEXT PRIMARY KEY, max_calls INTEGER NOT NULL, max_active_tasks INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS control_principals(
                tenant TEXT NOT NULL REFERENCES control_tenants(tenant), actor TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT UNIQUE NOT NULL, grants TEXT NOT NULL, expires_at BIGINT NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant,actor))""")
            db.execute("""CREATE TABLE IF NOT EXISTS control_external_identities(
                issuer TEXT NOT NULL, subject TEXT NOT NULL, tenant TEXT NOT NULL, actor TEXT NOT NULL,
                PRIMARY KEY(issuer,subject), UNIQUE(tenant,actor),
                FOREIGN KEY(tenant,actor) REFERENCES control_principals(tenant,actor))""")
            db.execute("""CREATE TABLE IF NOT EXISTS control_assignments(
                task_id TEXT PRIMARY KEY REFERENCES harness_tasks(id), tenant TEXT NOT NULL,
                requester TEXT NOT NULL, worker TEXT NOT NULL, reviewer TEXT NOT NULL,
                FOREIGN KEY(tenant,requester) REFERENCES control_principals(tenant,actor),
                FOREIGN KEY(tenant,worker) REFERENCES control_principals(tenant,actor),
                FOREIGN KEY(tenant,reviewer) REFERENCES control_principals(tenant,actor))""")
            db.execute("""CREATE INDEX IF NOT EXISTS control_assignment_tenant ON control_assignments(tenant)""")
            from harness_core.actions import schema as action_schema
            action_schema(db)
            fencing.schema(db)
            checkpoints.schema(db)
            from harness_core.execution import _schema
            _schema(db)
            db.execute("""CREATE TABLE IF NOT EXISTS control_proposals(
                task_id TEXT NOT NULL REFERENCES control_assignments(task_id), call_id TEXT NOT NULL,
                tool TEXT NOT NULL, arguments_json TEXT NOT NULL, binding TEXT NOT NULL,
                reviewer TEXT, approved INTEGER,
                PRIMARY KEY(task_id,call_id))""")
            db.execute(f"""CREATE TABLE IF NOT EXISTS control_audit(
                sequence {db.identity}, tenant TEXT, actor TEXT, role TEXT,
                action TEXT NOT NULL, outcome TEXT NOT NULL, task_id TEXT, subject TEXT, binding TEXT,
                at TEXT NOT NULL DEFAULT (CAST(CURRENT_TIMESTAMP AS TEXT)))""")

            db.execute("""CREATE TABLE IF NOT EXISTS control_plugin_versions(
                plugin_id TEXT NOT NULL, version TEXT NOT NULL, manifest_hash TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('enabled','draining','disabled')),
                PRIMARY KEY(plugin_id,version))""")
            for plugin_id, version, digest in registry.inventory():
                existing=db.execute("SELECT 1 FROM control_plugin_versions WHERE plugin_id=? AND version=?",
                                    (plugin_id,version)).fetchone()
                if existing is None:
                    # v1-v4 tasks are already pinned. Do not bless a different
                    # same-version manifest just because the catalog is new.
                    for row in db.execute("SELECT spec FROM harness_tasks WHERE plugin_id=?",
                                          (plugin_id,)).fetchall():
                        spec=json.loads(row["spec"])
                        if spec["version"]==version and spec["manifest_hash"]!=digest:
                            raise ValueError("plugin manifest mismatch with existing task")
                    db.execute("INSERT INTO control_plugin_versions VALUES(?,?,?,'enabled')",
                               (plugin_id,version,digest))
                self._require_plugin_catalog(db,plugin_id,version)

    def _require_plugin_catalog(self, db, plugin_id, version):
        plugin=self._registry.resolve(plugin_id,version)
        row=db.execute("SELECT * FROM control_plugin_versions WHERE plugin_id=? AND version=?",
                       (plugin_id,version)).fetchone()
        if row is None or row["manifest_hash"]!=plugin.manifest_hash:
            raise ValueError("plugin manifest mismatch; register a new version")
        return row

    def plugin_inventory(self):
        """Host inventory includes persisted state even for unloaded versions."""
        with self._store._tx(require_exclusive=True) as db:
            loaded={(p,v) for p,v,_ in self._registry.inventory()}
            return [{**dict(row),"loaded":(row["plugin_id"],row["version"]) in loaded}
                    for row in db.execute("SELECT * FROM control_plugin_versions ORDER BY plugin_id,version").fetchall()]

    def set_plugin_state(self, plugin_id, version, state):
        """Host admission control, not code unload or forced task interruption."""
        if state not in ("enabled","draining","disabled"):
            raise ValueError("invalid plugin state")
        with self._store._tx(require_exclusive=True) as db:
            self._require_plugin_catalog(db,plugin_id,version)
            if state=="disabled":
                for row in db.execute("""SELECT spec FROM harness_tasks WHERE plugin_id=?
                    AND status NOT IN ('succeeded','cancelled')""",(plugin_id,)).fetchall():
                    if json.loads(row["spec"])["version"]==version:
                        raise ValueError("plugin has unfinished tasks; drain or cancel first")
            db.execute("UPDATE control_plugin_versions SET state=? WHERE plugin_id=? AND version=?",
                       (state,plugin_id,version))
            self._event(db,None,"plugin_state_changed","allowed",subject=f"{plugin_id}@{version}:{state}")

    def rollback_plugin(self, plugin_id, current_version, target_version):
        """Atomic Host version admission switch; never migrate pinned tasks."""
        if current_version==target_version:
            raise ValueError("distinct rollback versions required")
        with self._store._tx(require_exclusive=True) as db:
            current=self._require_plugin_catalog(db,plugin_id,current_version)
            target=self._require_plugin_catalog(db,plugin_id,target_version)
            if current["state"]!="enabled" or target["state"] not in ("draining","disabled"):
                raise ValueError("rollback requires enabled source and inactive target")
            db.execute("UPDATE control_plugin_versions SET state='draining' WHERE plugin_id=? AND version=?",
                       (plugin_id,current_version))
            db.execute("UPDATE control_plugin_versions SET state='enabled' WHERE plugin_id=? AND version=?",
                       (plugin_id,target_version))
            self._event(db,None,"plugin_rollback","allowed",subject=f"{plugin_id}:{current_version}->{target_version}")

    @staticmethod
    def _event(db, principal, action, outcome, task_id=None, *, subject=None, binding=None):
        tenant, actor, role = (principal.tenant, principal.actor, principal.role) if principal else (None, None, None)
        db.execute("INSERT INTO control_audit(tenant,actor,role,action,outcome,task_id,subject,binding) VALUES(?,?,?,?,?,?,?,?)",
                   (tenant, actor, role, action, outcome, task_id, subject, binding))

    @staticmethod
    def _host(tenant):
        return _Principal(tenant, "host", "provisioner", ())

    def provision_tenant(self, tenant, *, max_calls=10, max_active_tasks=20):
        _id(tenant)
        _bounded_int(max_calls, 0, 100)
        _bounded_int(max_active_tasks, 1, 10000)
        with self._store._tx(require_exclusive=True) as db:
            if db.execute("SELECT 1 FROM control_tenants WHERE tenant=?", (tenant,)).fetchone():
                raise ValueError("tenant already exists")
            db.execute("INSERT INTO control_tenants VALUES(?,?,?)", (tenant, max_calls, max_active_tasks))
            self._event(db, self._host(tenant), "provision_tenant", "allowed")

    def issue_principal(self, tenant, actor, role, *, grants, ttl_seconds=86400):
        _id(tenant)
        _id(actor)
        if actor == "host" or role not in ROLES or not isinstance(grants, dict):
            raise ValueError("invalid principal")
        _bounded_int(ttl_seconds, 1, 30 * 86400)
        normalized = []
        for key, names in grants.items():
            if not isinstance(key, tuple) or len(key) != 2 or isinstance(names, str):
                raise ValueError("grant requires plugin and exact version, with tool collection")
            plugin = self._registry.resolve(*key)
            names = tuple(names)
            if any(type(name) is not str or plugin.tool(name) is None for name in names):
                raise ValueError("invalid grant tool")
            normalized.append({"plugin_id": plugin.plugin_id, "version": plugin.version,
                               "tools": sorted(set(names))})
        if len(normalized) > 100:
            raise ValueError("too many grants")
        encoded = encode({"grants": normalized}, 65536)
        token = secrets.token_urlsafe(32)
        with self._store._tx(require_exclusive=True) as db:
            if not db.execute("SELECT 1 FROM control_tenants WHERE tenant=?", (tenant,)).fetchone():
                raise ValueError("unknown tenant")
            if db.execute("SELECT 1 FROM control_principals WHERE tenant=? AND actor=?", (tenant, actor)).fetchone():
                raise ValueError("principal already exists; identities are not reused")
            db.execute("INSERT INTO control_principals(tenant,actor,role,token_hash,grants,expires_at) VALUES(?,?,?,?,?,?)",
                       (tenant, actor, role, _digest(token), encoded, int(time.time()) + ttl_seconds))
            self._event(db, self._host(tenant), "issue_principal", "allowed", subject=actor)
        return token

    def bind_external_identity(self,tenant,actor,subject):
        """Host-only immutable subject binding, invalidate local bearer."""
        _id(tenant);_id(actor)
        if (self._identity_verifier is None or not isinstance(subject,str)
            or not 1<=len(subject)<=255 or not subject.isprintable()):
            raise ValueError("configured identity provider and valid subject required")
        issuer=self._identity_verifier.issuer
        with self._store._tx(require_exclusive=True) as db:
            principal=self._actor(db,tenant,actor)
            if principal.role=="worker":
                raise ValueError("external human identity cannot be a worker")
            if db.execute("SELECT 1 FROM control_external_identities WHERE (issuer=? AND subject=?) OR (tenant=? AND actor=?)",
                          (issuer,subject,tenant,actor)).fetchone():
                raise ValueError("external identity already bound")
            db.execute("INSERT INTO control_external_identities VALUES(?,?,?,?)",(issuer,subject,tenant,actor))
            db.execute("UPDATE control_principals SET token_hash=? WHERE tenant=? AND actor=?",
                       (_digest(secrets.token_urlsafe(32)),tenant,actor))
            self._event(db,self._host(tenant),"bind_external_identity","allowed",subject=actor)

    def revoke_principal(self, tenant, actor):
        _id(tenant)
        _id(actor)
        with self._store._tx(require_exclusive=True) as db:
            if db.execute("UPDATE control_principals SET revoked=1 WHERE tenant=? AND actor=?", (tenant, actor)).rowcount != 1:
                raise ValueError("unknown principal")
            self._event(db, self._host(tenant), "revoke_principal", "allowed", subject=actor)

    def configure_route_guard(self, tenant, route, *, max_calls_per_minute=0,
                              failure_threshold=0, cooldown_seconds=60, max_latency_ms=0):
        """Host-only persistent route policy; no provider secrets or SDK."""
        from harness_core import route_guard
        _id(tenant)
        with self._store._tx(require_exclusive=True) as db:
            route_guard.configure(db,tenant,route,max_calls_per_minute=max_calls_per_minute,
                failure_threshold=failure_threshold,cooldown_seconds=cooldown_seconds,max_latency_ms=max_latency_ms)
            self._event(db,self._host(tenant),"configure_route_guard","allowed",subject=route)

    def quarantine_restored_actions(self, *, confirmed_stopped, confirmed_restored):
        """Host only: quarantine a restored snapshot before any dispatcher starts.

        A nonterminal snapshot row may have been dispatched after the backup.
        Neither its saved approval state nor a missing receipt authorizes replay.
        This operation never contacts an adapter and cannot discover actions
        absent from the snapshot. Such keys require separate external review.
        """
        if confirmed_stopped is not True or confirmed_restored is not True:
            raise ValueError("confirm restored snapshot and isolation of previous dispatchers")
        with self._store._tx(require_exclusive=True) as db:
            tenants=db.execute("SELECT DISTINCT tenant FROM action_policies").fetchall()
            disabled=db.execute("UPDATE action_policies SET enabled=0 WHERE enabled=1").rowcount
            quarantined=db.execute("""UPDATE action_outbox SET state='uncertain'
                WHERE state IN ('pending','ready','dispatching')""").rowcount
            for row in tenants:
                self._event(db,self._host(row["tenant"]),"action_restore_quarantine","allowed")
            return {"policies_disabled":disabled,"actions_quarantined":quarantined}

    def recover_task(self, tenant, task_id, *, confirmed_stopped):
        """Host-only administrative recovery after confirming a worker stopped."""
        _id(tenant)
        if confirmed_stopped is not True:
            raise ValueError("confirm previous worker stopped")
        with self._store._tx(require_exclusive=True) as db:
            if not db.execute("SELECT 1 FROM control_assignments WHERE tenant=? AND task_id=?",
                              (tenant, task_id)).fetchone():
                raise PermissionError("task unavailable")
            self._runtime.recover_abandoned(task_id, confirmed_stopped=True)
            self._event(db, self._host(tenant), "recover_task", "allowed", task_id)

    @staticmethod
    def _principal(row):
        if row is None or row["revoked"] or row["expires_at"] <= time.time():
            raise PermissionError("identity unavailable")
        return _Principal(row["tenant"], row["actor"], row["role"], tuple(json.loads(row["grants"])["grants"]))

    def _actor(self, db, tenant, actor):
        return self._principal(db.execute("SELECT * FROM control_principals WHERE tenant=? AND actor=?",
                                          (tenant, actor)).fetchone())

    def _authenticate(self, db, token, *, bind=False):
        if not isinstance(token,str) or not 1<=len(token)<=8192:
            raise PermissionError("identity unavailable")
        expires=None
        if "." in token:
            if self._identity_verifier is None:
                raise PermissionError("identity unavailable")
            issuer,subject,expires=self._identity_verifier.verify(token)
            row=db.execute("""SELECT p.* FROM control_external_identities e JOIN control_principals p
                ON p.tenant=e.tenant AND p.actor=e.actor WHERE e.issuer=? AND e.subject=?""",(issuer,subject)).fetchone()
        elif len(token)<=256:
            row=db.execute("SELECT * FROM control_principals WHERE token_hash=?",(_digest(token),)).fetchone()
        else:
            raise PermissionError("identity unavailable")
        principal=self._principal(row)
        if bind:
            db.bind_tenant(principal.tenant)
            principal=self._principal(row)
        if expires is not None and expires<=time.time():
            raise PermissionError("identity unavailable")
        return principal

    @staticmethod
    def _grant(principal, plugin_id, version, tools):
        if not any(g["plugin_id"] == plugin_id and g["version"] == version
                   and set(tools) <= set(g["tools"]) for g in principal.grants):
            raise PermissionError("capability not granted")

    @staticmethod
    def _role(principal, role):
        if principal.role != role:
            raise PermissionError("role not authorized")

    def _access(self, db, p, task_id, role=None):
        if role:
            self._role(p, role)
        row = db.execute("SELECT * FROM control_assignments WHERE task_id=? AND tenant=?",
                         (task_id, p.tenant)).fetchone()
        if row is None or (p.role != "auditor" and row[p.role] != p.actor):
            raise PermissionError("task unavailable")
        task = self._runtime.get_task(task_id)
        self._grant(p, task.plugin_id, task.version, task.allowed_tools)
        return task, row

    def _participants(self, db, assignment, task):
        for role in ("requester", "worker", "reviewer"):
            p = self._actor(db, assignment["tenant"], assignment[role])
            self._role(p, role)
            self._grant(p, task.plugin_id, task.version, task.allowed_tools)

    def _op(self, token, action, fn, task_id=None):
        p = None
        try:
            with self._store._tx(partitioned=True) as db:
                # Authentication derives the tenant from the trusted token digest,
                # not caller input. Recheck expiry after waiting for its row lock.
                p = self._authenticate(db, token, bind=True)
                result = fn(db, p)
                # A direct tool exception that consumed its budget must commit.
                outcome = "failed" if isinstance(result, _ToolFailure) else "allowed"
                if action!="audit_page":
                    self._event(db, p, action, outcome, task_id)
        except (PermissionError, ValueError, KeyError, RuntimeError):
            # Do not log credentials, arguments, exceptions, or foreign task IDs.
            with self._store._tx() as db:
                self._event(db, p, action, "denied")
            raise
        if isinstance(result, _ToolFailure):
            raise RuntimeError("tool execution failed")
        return result

    def session(self, token, *, fence=None):
        # Authentication and execution fence are checked inside every task operation.
        if fence is not None and not isinstance(fence,fencing.LeaseFence):
            raise ValueError("invalid execution fence")
        return ManagedRuntime(self, token, fence=fence)


class _ToolFailure:
    pass


class ManagedRuntime:
    """Scoped facade; the trusted host must not expose its Python internals."""
    def __init__(self, plane, token, *, fence=None):
        self._plane = plane
        self._token = token
        self._fence = fence
        self.path = plane.path

    def _op(self, action, fn, task_id=None):
        return self._plane._op(self._token, action, fn, task_id)

    def _task_op(self, action, task_id, role, fn):
        def operation(db, p):
            task, assignment = self._plane._access(db, p, task_id, role)
            if p.role=="worker":
                fencing.require(db,task_id,self._fence)
            elif self._fence is not None:
                raise PermissionError("execution fence requires worker identity")
            return fn(db, p, task, assignment)
        return self._op(action, operation, task_id)

    def admin_overview(self):
        """Tenant auditor sees identities and own grants, never credentials."""
        def read(db,p):
            self._plane._role(p,"auditor")
            rows=db.execute("""SELECT p.actor,p.role,p.revoked,p.expires_at,
                CASE WHEN e.actor IS NULL THEN 0 ELSE 1 END AS external
                FROM control_principals p LEFT JOIN control_external_identities e
                ON e.tenant=p.tenant AND e.actor=p.actor WHERE p.tenant=? ORDER BY p.actor LIMIT 1000""",
                (p.tenant,)).fetchall()
            plugins=[]
            for grant in p.grants:
                row=db.execute("SELECT state FROM control_plugin_versions WHERE plugin_id=? AND version=?",
                               (grant["plugin_id"],grant["version"])).fetchone()
                plugins.append({**grant,"state":row["state"] if row else "unavailable"})
            return {"tenant":p.tenant,"actor":p.actor,"role":p.role,"principals":[dict(r) for r in rows],"plugins":plugins}
        return self._op("admin_overview",read)

    def audit_page(self,*,after=0,limit=100):
        _bounded_int(after,0,2**63-1);_bounded_int(limit,1,100)
        def read(db,p):
            self._plane._role(p,"auditor")
            rows=db.execute("""SELECT sequence,actor,role,action,outcome,task_id,at,
                CASE WHEN action IN ('action_proposed','action_approved','action_rejected','action_reserved',
                'action_cancelled','action_claim_expired','action_succeeded','action_uncertain','action_reconciled','action_still_uncertain')
                THEN subject ELSE NULL END AS action_id FROM control_audit
                WHERE tenant=? AND sequence>? ORDER BY sequence LIMIT ?""",(p.tenant,after,limit)).fetchall()
            events=[dict(r) for r in rows]
            return {"events":events,"next_cursor":events[-1]["sequence"] if events else after}
        return self._op("audit_page",read)

    def create_task(self, *, worker, reviewer, **spec):
        def create(db, p):
            plane = self._plane
            plane._role(p, "requester")
            _id(worker)
            _id(reviewer)
            tools = spec.get("allowed_tools", ())
            if isinstance(tools, str):
                raise ValueError("invalid tool grants")
            tools = tuple(tools)
            plugin_id, version = spec["plugin_id"], spec["version"]
            for participant, role in ((p, "requester"), (plane._actor(db, p.tenant, worker), "worker"),
                                      (plane._actor(db, p.tenant, reviewer), "reviewer")):
                plane._role(participant, role)
                plane._grant(participant, plugin_id, version, tools)
            if plane._require_plugin_catalog(db,plugin_id,version)["state"]!="enabled":
                raise PermissionError("plugin version is not accepting new tasks")
            cap = db.execute("SELECT * FROM control_tenants WHERE tenant=?", (p.tenant,)).fetchone()
            calls = _bounded_int(spec.get("max_calls", 1), 0, 100)
            active = db.execute("""SELECT count(*) AS active FROM control_assignments a JOIN harness_tasks t ON t.id=a.task_id
                WHERE a.tenant=? AND t.status NOT IN ('succeeded','cancelled')""", (p.tenant,)).fetchone()["active"]
            if calls > cap["max_calls"] or active >= cap["max_active_tasks"]:
                raise PermissionError("tenant resource limit")
            task = plane._runtime.create_task(**{**spec, "allowed_tools": tools})
            db.execute("INSERT INTO control_assignments VALUES(?,?,?,?,?)", (task.id, p.tenant, p.actor, worker, reviewer))
            plane._event(db, p, "task_created", "allowed", task.id)
            return task
        return self._op("create_task", create)

    def get_task(self, task_id):
        return self._task_op("read_task", task_id, None, lambda db, p, task, a: task)

    def list_tasks(self, *, plugin_id=None, limit=20):
        _bounded_int(limit, 1, 100)
        def scoped(db, p):
            query = "SELECT t.id FROM control_assignments a JOIN harness_tasks t ON t.id=a.task_id WHERE a.tenant=?"
            parameters=(p.tenant,)
            if plugin_id is not None:
                query+=" AND t.plugin_id=?"
                parameters+=(plugin_id,)
            rows=db.execute(query+f" ORDER BY t.{db.order_column} DESC",parameters)
            result = []
            for row in rows:
                try:
                    task, _ = self._plane._access(db, p, row["id"])
                except PermissionError:
                    continue
                result.append(task)
                if len(result) >= limit:
                    break
            return result
        return self._op("list_tasks", scoped)

    def claim(self, task_id, expected, *, execution_policy=None):
        def claim(db, p, task, a):
            self._plane._participants(db, a, task)
            # Check and claim in the same transaction: an H1 caller must not
            # race past configuration of a pinned H2 task.
            from harness_core.execution import ExecutionLedger, RunPolicy
            run = db.execute("SELECT 1 FROM execution_runs WHERE task_id=?", (task.id,)).fetchone()
            if run:
                if not isinstance(execution_policy, RunPolicy):
                    raise PermissionError("H2 claim requires pinned execution policy")
                ExecutionLedger._pin(db, task, execution_policy)
            elif execution_policy is not None:
                raise PermissionError("configure H2 execution first")
            self._plane._runtime.claim(task.id, expected)
        return self._task_op("claim", task_id, "worker", claim)

    def finish(self, task_id, status, answer=None):
        return self._task_op("finish", task_id, "worker",
                             lambda db, p, task, a: self._plane._runtime.finish(task.id, status, answer))

    def recover_abandoned(self, task_id, *, confirmed_stopped):
        if confirmed_stopped is not True:
            raise ValueError("confirm the previous worker stopped")
        return self.finish(task_id, "failed")

    def cancel_task(self, task_id):
        def cancel(db, p, task, a):
            if task.status not in {"created", "waiting_approval", "failed"}:
                raise PermissionError("task cannot be cancelled")
            db.execute("UPDATE harness_tasks SET status='cancelled' WHERE id=?", (task.id,))
            self._plane._store._event(db, task.id, "cancelled")
        return self._task_op("cancel_task", task_id, "requester", cancel)

    def prepare_call(self, task_id, call_id, name, args):
        def propose(db, p, task, a):
            self._plane._participants(db, a, task)
            req = self._plane._runtime.prepare_call(task.id, call_id, name, args)
            old = db.execute("SELECT binding FROM control_proposals WHERE task_id=? AND call_id=?",
                             (task.id, call_id)).fetchone()
            if old is None:
                db.execute("INSERT INTO control_proposals(task_id,call_id,tool,arguments_json,binding) VALUES(?,?,?,?,?)",
                           (task.id, call_id, name, req.arguments_json, req.binding))
            elif old["binding"] != req.binding:
                raise PermissionError("proposal binding mismatch")
            return req
        return self._task_op("propose", task_id, "worker", propose)

    def _proposal(self, db, task, call_id):
        row = db.execute("SELECT * FROM control_proposals WHERE task_id=? AND call_id=?",
                         (task.id, call_id)).fetchone()
        if row is None:
            raise PermissionError("proposal unavailable")
        req = self._plane._runtime.prepare_call(task.id, call_id, row["tool"], json.loads(row["arguments_json"]))
        if row["binding"] != req.binding:
            raise PermissionError("proposal binding mismatch")
        return req, row

    def pending_request(self, task_id, call_id):
        return self._task_op("read_proposal", task_id, "reviewer",
                             lambda db, p, task, a: self._proposal(db, task, call_id)[0])

    def record_decision(self, approval, *, approve):
        if not isinstance(approval, ApprovalRequest) or type(approve) is not bool:
            raise ValueError("invalid approval")
        def review(db, p, task, a):
            self._plane._participants(db, a, task)
            current, row = self._proposal(db, task, approval.call_id)
            if current != approval or (approve and current.calls_remaining <= 0):
                raise PermissionError("approval binding or budget mismatch")
            if row["approved"] is not None:
                if row["reviewer"] != p.actor or row["approved"] != int(approve):
                    raise PermissionError("decision is immutable")
                return
            db.execute("UPDATE control_proposals SET reviewer=?,approved=? WHERE task_id=? AND call_id=?",
                       (p.actor, int(approve), task.id, approval.call_id))
            self._plane._event(db, p, "review_approved" if approve else "review_rejected",
                               "allowed", task.id, binding=current.binding)
        return self._task_op("review", approval.task_id, "reviewer", review)

    def _reviewed(self, db, task, a, request, approve):
        self._plane._participants(db, a, task)
        current, row = self._proposal(db, task, request.call_id)
        if current.binding != request.binding or row["reviewer"] != a["reviewer"] or row["approved"] != int(approve):
            raise PermissionError("matching independent review required")
        return current

    def check_review(self, approval, *, approve):
        if not isinstance(approval, ApprovalRequest) or type(approve) is not bool:
            raise ValueError("invalid approval")
        return self._task_op("check_review", approval.task_id, "worker",
                             lambda db, p, task, a: self._reviewed(db, task, a, approval, approve))

    def confirm_decision(self, approval, *, approve):
        if not isinstance(approval, ApprovalRequest) or type(approve) is not bool:
            raise ValueError("invalid approval")
        def confirm(db, p, task, a):
            current = self._reviewed(db, task, a, approval, approve)
            self._plane._runtime.record_decision(current, approve=approve)
        return self._task_op("confirm_review", approval.task_id, "worker", confirm)

    def execute(self, task_id, call_id, name, args):
        def execute(db, p, task, a):
            runtime = self._plane._runtime
            req = runtime.prepare_call(task.id, call_id, name, args)
            current = self._reviewed(db, task, a, req, True)
            runtime.record_decision(current, approve=True)
            try:
                return runtime.execute(task.id, call_id, name, args)
            except RuntimeError as exc:
                if str(exc) != "tool execution failed":
                    raise
                return _ToolFailure()
        return self._task_op("execute", task_id, "worker", execute)

    def plugin_for(self, task):
        # Never trust a caller-provided task snapshot.
        def get(db, p, current, a):
            if current.task_hash != task.task_hash:
                raise PermissionError("task snapshot mismatch")
            self._plane._participants(db, a, current)
            return self._plane._runtime.plugin_for(current)
        return self._task_op("plugin", task.id, "worker", get)

    def context_summary(self, task):
        return self._task_op("context_summary", task.id, "worker",
                             lambda db, p, current, a: self._plane._runtime.context_summary(current))

    def model_result(self, task_id, name, result):
        return self._task_op("model_result", task_id, "worker",
                             lambda db, p, task, a: self._plane._runtime.model_result(task.id, name, result))

    def get_result(self, task_id, call_id):
        return self._task_op("read_result", task_id, None,
                             lambda db, p, task, a: self._plane._runtime.get_result(task.id, call_id))

    def audit(self, task_id):
        return self._task_op("read_audit", task_id, None,
                             lambda db, p, task, a: self._plane._runtime.audit(task.id))

    def security_audit(self, *, limit=100):
        _bounded_int(limit, 1, 1000)
        def logs(db, p):
            self._plane._role(p, "auditor")
            return [dict(row) for row in db.execute(
                "SELECT * FROM control_audit WHERE tenant=? ORDER BY sequence DESC LIMIT ?", (p.tenant, limit))]
        return self._op("security_audit", logs)
