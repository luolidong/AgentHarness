"""Worker fencing and automatic recovery contracts on both relational backends."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import time
import unittest
from uuid import uuid4

from harness_core import ControlPlane, PluginRegistry
from harness_core.execution import ExecutionLedger, ModelReply, RunPolicy
from harness_plugins.support import support_plugin
from harness_service.queue import RelationalTaskQueue, ServiceProfile
from harness_service.worker import AdapterCatalog, Worker


class LeaseContracts:
    def setUp(self):
        from harness_core.fencing import LeasePolicy
        self.registry=PluginRegistry()
        self.registry.register(support_plugin())
        self.plane=self.open_plane(initialize=True)
        self.policy=RunPolicy(route="lease-test",adapter="structured",max_model_calls=12)
        self.profile=ServiceProfile("demo",self.policy,"worker","reviewer",("alpha",),
                                    lease=LeasePolicy(seconds=3,max_recoveries=2))
        self.queue=RelationalTaskQueue(self.plane,[self.profile])
        self.plane.provision_tenant("alpha")
        self.tokens={r:self.plane.issue_principal("alpha",r,r,grants={("support","1.0.0"):["support_counts"]})
                     for r in ("requester","worker","reviewer","auditor")}
        self.spec=dict(profile="demo",plugin_id="support",version="1.0.0",skill="triage",
                       goal="Fixture analysis",context={"tickets":[{"id":"T-1","category":"login","status":"open"}]},
                       allowed_tools=["support_counts"],max_calls=1)

    def task(self,key="key"):
        return self.queue.submit(self.tokens["requester"],key,self.spec)

    def expire(self,task_id):
        # Deterministic fault injection; production uses the database clock.
        with self.plane._store._tx() as db:
            db.execute("UPDATE control_fences SET expires_ms=0 WHERE task_id=?",(task_id,))

    def reopened(self):
        return RelationalTaskQueue(self.open_plane(),[self.profile])

    def catalog(self,provider=None):
        from harness_core.adapters.structured import StructuredAgent
        class Provider:
            route="lease-test"
            def generate(self,request,*,max_output_tokens):
                if not request["plan"]:
                    return ModelReply({"kind":"plan","steps":["Analyze"]})
                if request["plan"][0]["status"]=="pending":
                    return ModelReply({"kind":"tool","step":1,"tool":"support_counts","arguments":{}})
                return ModelReply({"kind":"final","answer":"Complete"})
        c=AdapterCatalog()
        c.register("lease-test","structured",lambda s,p,t:StructuredAgent(s,p,provider or Provider()))
        return c

    def test_stale_epoch_cannot_mutate_or_settle_model_and_recovery_preserves_budget(self):
        task=self.task()
        tid=task["id"]
        first=self.queue.claim(self.tokens["worker"])
        self.assertEqual(first.fence.generation,1)
        old=self.queue.session(self.tokens["worker"],first)
        with self.assertRaises(PermissionError):
            self.plane.session(self.tokens["worker"]).claim(tid,"created",execution_policy=self.policy)
        old.claim(tid,"created",execution_policy=self.policy)
        ledger=ExecutionLedger(old)
        attempt,_=ledger.reserve(tid,self.policy,{"request":"abandoned"})
        self.expire(tid)
        with self.assertRaises(PermissionError):
            self.queue.heartbeat(self.tokens["worker"],first)
        with self.assertRaises(PermissionError):
            old.finish(tid,"succeeded","stale")
        with ThreadPoolExecutor(max_workers=3) as pool:
            claimed=[c for c in pool.map(lambda _:self.reopened().claim(self.tokens["worker"]),range(3)) if c]
        self.assertEqual(len(claimed),1)
        new=claimed[0]
        self.assertEqual((new.fence.generation,new.action),(2,"retry"))
        for action in (lambda:old.claim(tid,"failed",execution_policy=self.policy),
                       lambda:old.prepare_call(tid,"stale","support_counts",{}),
                       lambda:old.execute(tid,"stale","support_counts",{}),
                       lambda:ledger.settle(tid,self.policy,attempt,"succeeded",1),
                       lambda:self.queue.settle(self.tokens["worker"],first,error=True)):
            with self.assertRaises(PermissionError):
                action()
        new_session=self.queue.session(self.tokens["worker"],new)
        new_session.claim(tid,"failed",execution_policy=self.policy)
        with self.assertRaises(PermissionError):
            ExecutionLedger(new_session).settle(tid,self.policy,attempt,"succeeded",1)
        new_session.finish(tid,"succeeded","recovered")
        self.queue.settle(self.tokens["worker"],new)
        snap=self.queue.execution(self.tokens["requester"],tid)
        self.assertEqual(snap["trace"][0]["status"],"reserved")
        self.assertEqual(snap["usage"]["model_calls"],1)
        self.assertEqual(self.queue.get(self.tokens["requester"],tid)["answer"],"recovered")

    def test_expired_approval_restores_exact_proposal_and_tool_runs_once(self):
        task=self.task()
        tid=task["id"]
        first=self.queue.claim(self.tokens["worker"])
        adapter=self.catalog().build(self.queue.session(self.tokens["worker"],first),first.policy,tid)
        self.assertEqual(adapter.start(tid).status,"waiting_approval")
        req=adapter.pending(tid)
        self.expire(tid)
        q=self.reopened()
        self.assertTrue(Worker(q,self.tokens["worker"],self.catalog()).run_once())
        pending=q.pending(self.tokens["reviewer"],tid)
        self.assertEqual(pending["binding"],req.binding)
        self.assertEqual(pending["call_id"],req.call_id)
        q.review(self.tokens["reviewer"],tid,pending["call_id"],pending["binding"],True)
        self.assertTrue(Worker(self.reopened(),self.tokens["worker"],self.catalog()).run_once())
        self.assertEqual(q.get(self.tokens["requester"],tid)["calls_used"],1)
        self.assertEqual(q.result(self.tokens["requester"],tid,req.call_id)["total"],1)
        self.assertEqual(q.execution(self.tokens["requester"],tid)["usage"]["model_calls"],3)

    def test_recover_already_reviewed_and_completed_without_duplicate_model_call(self):
        task=self.task()
        tid=task["id"]
        # Park and approve normally.
        Worker(self.queue,self.tokens["worker"],self.catalog()).run_once()
        pending=self.queue.pending(self.tokens["reviewer"],tid)
        self.queue.review(self.tokens["reviewer"],tid,pending["call_id"],pending["binding"],True)
        first=self.queue.claim(self.tokens["worker"])
        self.assertEqual(first.action,"resume")
        self.expire(tid)
        q=self.reopened()
        # Reconstruct exactly the approved pending call; do not ask the model again.
        Worker(q,self.tokens["worker"],self.catalog()).run_once()
        second=q.claim(self.tokens["worker"])
        self.assertEqual(second.action,"resume")
        req,approved=q.reviewed(self.tokens["worker"],second)
        self.assertEqual(req.binding,pending["binding"])
        self.assertTrue(approved)
        adapter=self.catalog().build(q.session(self.tokens["worker"],second),second.policy,tid)
        self.assertEqual(adapter.decide(tid,req,approve=True).status,"succeeded")
        # Process loss after durable finish but before settlement: no replay.
        self.expire(tid)
        self.assertIsNone(q.claim(self.tokens["worker"]))
        done=q.get(self.tokens["requester"],tid)
        self.assertEqual((done["queue"],done["calls_used"]),("done",1))
        self.assertEqual(q.execution(self.tokens["requester"],tid)["usage"]["model_calls"],3)

    def test_expiry_sweep_is_limited_to_assigned_worker_and_tenant(self):
        task=self.task()
        first=self.queue.claim(self.tokens["worker"])
        self.expire(task["id"])
        grants={("support","1.0.0"):["support_counts"]}
        other=self.plane.issue_principal("alpha","other-worker","worker",grants=grants)
        self.plane.provision_tenant("beta")
        foreign=self.plane.issue_principal("beta","worker","worker",grants=grants)
        self.assertIsNone(self.queue.claim(other))
        self.assertIsNone(self.queue.claim(foreign))
        view=self.queue.get(self.tokens["requester"],task["id"])
        self.assertEqual((view["queue"],view["lease"]["generation"]),("claimed",first.fence.generation))
        self.assertEqual(self.queue.claim(self.tokens["worker"]).fence.generation,2)

    def test_recovery_limit_and_pinned_profile(self):
        task=self.task()
        tid=task["id"]
        # Changing deployment profiles must not disable fencing for persisted tasks.
        q=RelationalTaskQueue(self.open_plane(),[replace(self.profile,lease=None)])
        for generation in (1,2,3):
            claim=q.claim(self.tokens["worker"])
            self.assertEqual(claim.fence.generation,generation)
            self.expire(tid)
        self.assertIsNone(q.claim(self.tokens["worker"]))
        view=q.get(self.tokens["requester"],tid)
        self.assertEqual((view["queue"],view["reason"]),("blocked","lease_recovery_limit"))
        self.assertEqual(view["lease"]["recoveries"],2)
        q.retry(self.tokens["requester"],tid)
        self.assertEqual(q.claim(self.tokens["worker"]).fence.generation,4)

    def test_heartbeat_and_scope(self):
        first=self.task()
        other=self.task("other")
        claim=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],claim)
        with self.assertRaises(PermissionError):
            runtime.get_task(other["id"])
        before=self.queue.get(self.tokens["requester"],first["id"])["lease"]["expires_ms"]
        time.sleep(.02)
        self.queue.heartbeat(self.tokens["worker"],claim)
        after=self.queue.get(self.tokens["requester"],first["id"])["lease"]["expires_ms"]
        self.assertGreater(after,before)
        self.plane.revoke_principal("alpha","reviewer")
        with self.assertRaises(PermissionError):
            self.queue.heartbeat(self.tokens["worker"],claim)

    def test_multi_worker_pool_and_exact_results(self):
        tasks=[self.task("pool-"+str(i)) for i in range(8)]
        def drain(_):
            q=self.reopened()
            w=Worker(q,self.tokens["worker"],self.catalog())
            count=0
            while w.run_once():
                count+=1
            return count
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(drain,range(4))),len(tasks))
        for t in tasks:
            p=self.queue.pending(self.tokens["reviewer"],t["id"])
            self.queue.review(self.tokens["reviewer"],t["id"],p["call_id"],p["binding"],True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(drain,range(4))),len(tasks))
        self.assertEqual(self.queue.metrics(self.tokens["auditor"])["done"],len(tasks))
        self.assertTrue(all(self.queue.get(self.tokens["requester"],t["id"])["calls_used"]==1 for t in tasks))

    def test_killed_worker_process_automatically_recovers_after_database_deadline(self):
        # Real separate process acquires, starts and reserves a model call,
        # then is abruptly terminated with no opportunity to release its claim.
        task=self.task()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            token_file=root/"worker.token"
            token_file.write_text(self.tokens["worker"],encoding="utf-8")
            token_file.chmod(0o600)
            flags=self.child_flags(root)
            script="""
import sys,time
from pathlib import Path
from harness_core import ControlPlane,PluginRegistry,PostgresBackend
from harness_core.execution import ExecutionLedger
from harness_plugins.support import support_plugin
from harness_service.queue import RelationalTaskQueue
token=Path(sys.argv[1]).read_text()
r=PluginRegistry();r.register(support_plugin())
if sys.argv[3]=='sqlite':
    plane=ControlPlane(r,sys.argv[4])
else:
    plane=ControlPlane(r,backend=PostgresBackend(Path(sys.argv[4]).read_text(),schema=sys.argv[5]))
q=RelationalTaskQueue(plane,[])
c=q.claim(token)
runtime=q.session(token,c)
runtime.claim(c.task_id,'created',execution_policy=c.policy)
ExecutionLedger(runtime).reserve(c.task_id,c.policy,{'request':'process-loss'})
Path(sys.argv[2]).write_text('ready')
while True: time.sleep(1)
"""
            signal_file=root/"ready"
            process=subprocess.Popen([sys.executable,"-c",script,str(token_file),str(signal_file),*flags],
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                deadline=time.monotonic()+10
                while not signal_file.exists():
                    if process.poll() is not None or time.monotonic()>deadline:
                        self.fail("worker subprocess failed to claim and reserve")
                    time.sleep(.05)
                process.kill()
                process.communicate(timeout=5)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
            q=self.reopened()
            view=q.get(self.tokens["requester"],task["id"])
            self.assertEqual(view["queue"],"claimed")
            # Wait using real database expiry (not a mocked timestamp).
            deadline=time.monotonic()+8
            while not Worker(q,self.tokens["worker"],self.catalog()).run_once():
                if time.monotonic()>deadline:
                    self.fail("expired worker was not recovered")
                time.sleep(.1)
            self.assertEqual(q.get(self.tokens["requester"],task["id"])["queue"],"parked")
            pending=q.pending(self.tokens["reviewer"],task["id"])
            q.review(self.tokens["reviewer"],task["id"],pending["call_id"],pending["binding"],True)
            Worker(self.reopened(),self.tokens["worker"],self.catalog()).run_once()
            done=q.get(self.tokens["requester"],task["id"])
            self.assertEqual((done["queue"],done["calls_used"]),("done",1))
            trace=q.execution(self.tokens["requester"],task["id"])["trace"]
            self.assertEqual(trace[0]["status"],"reserved")
            self.assertEqual(len(trace),4)

    def test_v1_requires_offline_upgrade_preserving_unleased_tasks(self):
        # Emulate a v1 deployment with its original CHECK constraint. Existing
        # unleased tasks remain accessible; no implicit conversion to leases.
        q=RelationalTaskQueue(self.plane,[replace(self.profile,lease=None)])
        legacy=q.submit(self.tokens["requester"],"legacy",self.spec)
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE control_fences")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=1))")
            db.execute("INSERT INTO control_mode VALUES(1)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        plane=self.open_plane(upgrade=True)
        q=RelationalTaskQueue(plane,[self.profile])
        self.assertIsNone(q.get(self.tokens["requester"],legacy["id"])["lease"])
        with plane._store._tx() as db:
            self.assertEqual(db.execute("SELECT version FROM control_mode").fetchone()["version"],3)
        claim=q.claim(self.tokens["worker"])
        self.assertIsNone(claim.fence)

    def test_v2_offline_upgrade_preserves_existing_fence_and_budget(self):
        tid=self.task()["id"]
        first=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],first)
        runtime.claim(tid,"created",execution_policy=self.policy)
        ExecutionLedger(runtime).reserve(tid,self.policy,{"request":"prior version"})
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE graph_writes")
            db.execute("DROP TABLE graph_checkpoints")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=2))")
            db.execute("INSERT INTO control_mode VALUES(2)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        q=RelationalTaskQueue(self.open_plane(upgrade=True),[self.profile])
        self.assertEqual(q.get(self.tokens["requester"],tid)["lease"]["generation"],1)
        self.assertEqual(q.execution(self.tokens["requester"],tid)["usage"]["model_calls"],1)
        self.expire(tid)
        self.assertEqual(q.claim(self.tokens["worker"]).fence.generation,2)

    def test_graph_policy_cannot_enable_automatic_recovery(self):
        from harness_core.fencing import LeasePolicy
        with self.assertRaises(ValueError):
            replace(self.profile,policy=RunPolicy(route="graph",adapter="deep-agents"),
                    lease=LeasePolicy(seconds=3))

    def test_heartbeat_runs_during_slow_provider(self):
        import threading
        entered=threading.Event()
        proceed=threading.Event()
        class SlowProvider:
            route="lease-test"
            def generate(self,request,*,max_output_tokens):
                if not request["plan"]:
                    entered.set()
                    if not proceed.wait(10):
                        raise RuntimeError("test timed out")
                    return ModelReply({"kind":"plan","steps":["Analyze"]})
                return ModelReply({"kind":"final","answer":"Complete"})
        task=self.task()
        runner=Worker(self.queue,self.tokens["worker"],self.catalog(SlowProvider()))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(runner.run_once)
            try:
                self.assertTrue(entered.wait(5))
                time.sleep(3.4)  # original lease has elapsed, heartbeats keep it alive
                self.assertIsNone(self.reopened().claim(self.tokens["worker"]))
            finally:
                proceed.set()
            self.assertTrue(future.result(timeout=10))
        self.assertEqual(self.queue.get(self.tokens["requester"],task["id"])["queue"],"done")


class SQLiteLeaseTest(LeaseContracts,unittest.TestCase):
    def child_flags(self,root):
        return ["sqlite",str(self.db)]

    def open_plane(self,initialize=False,upgrade=False):
        if initialize:
            tmp=tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.db=Path(tmp.name)/"leases.sqlite"
        return ControlPlane(self.registry,self.db,upgrade=upgrade)


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresLeaseTest(LeaseContracts,unittest.TestCase):
    def child_flags(self,root):
        file=root/"connection.dsn"
        file.write_text(self.dsn,encoding="utf-8")
        file.chmod(0o600)
        return ["postgres",str(file),self.schema]

    def open_plane(self,initialize=False,upgrade=False):
        from harness_core.storage import PostgresBackend
        if initialize:
            import psycopg
            from psycopg import sql
            self.dsn=os.environ["HARNESS_TEST_POSTGRES_DSN"]
            self.schema="qh_lease_"+uuid4().hex
            def cleanup():
                with psycopg.connect(self.dsn,autocommit=True) as db:
                    db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))
            self.addCleanup(cleanup)
        return ControlPlane(self.registry,backend=PostgresBackend(self.dsn,schema=self.schema),initialize=initialize,upgrade=upgrade)
