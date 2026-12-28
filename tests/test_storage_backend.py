"""Persistent backend contracts. PostgreSQL tests require an explicitly supplied test DSN."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import patch

from harness_core import ControlPlane, PluginRegistry
from harness_plugins.support import support_plugin
from harness_service.demo import open_demo, issue_demo_identities


class StorageContractTest(unittest.TestCase):
    def test_explicit_sqlite_backend_is_compatible_and_rolls_back(self):
        from harness_core.storage import SQLiteBackend
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"explicit.sqlite"
            registry=PluginRegistry()
            registry.register(support_plugin())
            plane=ControlPlane(registry,backend=SQLiteBackend(path))
            with self.assertRaisesRegex(RuntimeError,"abort"):
                with plane._store._tx():
                    plane.provision_tenant("rollback")
                    raise RuntimeError("abort")
            reopened=ControlPlane(registry,path)
            reopened.provision_tenant("rollback")
            self.assertEqual(reopened.path,str(path))
            with self.assertRaises(ValueError):
                ControlPlane(registry,path,backend=SQLiteBackend(path))

    def test_postgres_descriptor_never_exposes_dsn_and_rejects_unsafe_schema(self):
        from harness_core.storage import PostgresBackend
        secret="postgresql://example:secret-placeholder@localhost/unused"
        backend=PostgresBackend(secret,schema="test_harness")
        self.assertNotIn("secret-placeholder",repr(backend))
        self.assertNotIn("secret-placeholder",backend.path)
        for size in (-1,33,True):
            with self.assertRaises(ValueError):
                PostgresBackend(secret,pool_size=size)
        for schema in ("public","pg_catalog","a;DROP TABLE x","", "A"*70):
            with self.assertRaises(ValueError):
                PostgresBackend(secret,schema=schema)


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgreSQLContractTest(unittest.TestCase):
    def setUp(self):
        from harness_core.storage import PostgresBackend
        self.dsn=os.environ["HARNESS_TEST_POSTGRES_DSN"]
        self.schema="qh_test_"+uuid4().hex
        self.addCleanup(self.cleanup_schema)
        self.backend=PostgresBackend(self.dsn,schema=self.schema)
        self.plane,self.queue,self.catalog=open_demo(backend=self.backend,initialize=True)
        self.tokens=issue_demo_identities(self.plane)

    def test_bounded_pooled_transactions_reuse_connections_and_discard_failures(self):
        from harness_core.storage import PostgresBackend, StorageUnavailable
        backend=PostgresBackend(self.dsn,schema=self.schema,pool_size=2)
        self.addCleanup(backend.close)
        def pid(db):
            return db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
        with backend.transaction() as db:
            first=pid(db)
        with backend.transaction() as db:
            self.assertEqual(pid(db),first)
            db.execute("SET LOCAL statement_timeout = '123ms'")
        with backend.transaction() as db:
            self.assertEqual(db.execute("SHOW statement_timeout").fetchone()["statement_timeout"],"30s")
        with self.assertRaisesRegex(RuntimeError,"abort"):
            with backend.transaction() as db:
                db.execute("INSERT INTO control_tenants VALUES('pool_rollback',1,1)")
                raise RuntimeError("abort")
        with backend.transaction() as db:
            self.assertNotEqual(pid(db),first)
            self.assertIsNone(db.execute("SELECT 1 FROM control_tenants WHERE tenant='pool_rollback'").fetchone())
        with ThreadPoolExecutor(max_workers=6) as pool:
            def read(_):
                with backend.transaction() as db:
                    return pid(db)
            self.assertLessEqual(len(set(pool.map(read,range(12)))),2)
        backend.close()
        with self.assertRaises(StorageUnavailable):
            with backend.transaction():
                pass

    def test_real_postgres_connection_loss_during_transaction(self):
        from harness_core.storage import PostgresBackend, StorageUnavailable
        import psycopg
        backend=PostgresBackend(self.dsn,schema=self.schema,pool_size=1)
        self.addCleanup(backend.close)
        with self.assertRaises(StorageUnavailable):
            with backend.transaction() as db:
                pid=db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
                db.execute("INSERT INTO control_tenants VALUES('killed_transaction',1,1)")
                with psycopg.connect(self.dsn,autocommit=True) as admin:
                    self.assertTrue(admin.execute("SELECT pg_terminate_backend(%s)",(pid,)).fetchone()[0])
                db.execute("SELECT 1")
        # No replay; a fresh connection sees the rollback.
        with backend.transaction() as db:
            self.assertNotEqual(db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"],pid)
            self.assertIsNone(db.execute("SELECT 1 FROM control_tenants WHERE tenant='killed_transaction'").fetchone())

    def cleanup_schema(self):
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.dsn,autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def reopen(self):
        from harness_core.storage import PostgresBackend
        return open_demo(backend=PostgresBackend(self.dsn,schema=self.schema))

    def spec(self,plugin="support"):
        if plugin=="support":
            skill,tool,context="triage","support_counts",{"tickets":[{"id":"T-1","category":"login","status":"open"}]}
        else:
            skill,tool,context="research","quant_metrics",{"kind":"prices","payload":[100,110]}
        return dict(profile="demo",plugin_id=plugin,version="1.0.0",goal="Offline test",
                    skill=skill,allowed_tools=[tool],context=context,max_calls=1)

    def test_concurrent_idempotency_claim_approval_and_reopened_results(self):
        from harness_service.worker import Worker
        def submit(_):
            _,q,_=self.reopen()
            return q.submit(self.tokens["requester"],"same-request",self.spec())["id"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids=list(pool.map(submit,range(4)))
        self.assertEqual(len(set(ids)),1)
        tid=ids[0]
        def claim(_):
            _,q,_=self.reopen()
            return q.claim(self.tokens["worker"])
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims=[c for c in pool.map(claim,range(4)) if c]
        self.assertEqual(len(claims),1)
        with self.assertRaises(PermissionError):
            self.queue.cancel(self.tokens["requester"],tid)
        self.queue.recover_claim("demo",tid,confirmed_stopped=True)
        with self.assertRaises(PermissionError):
            self.queue.settle(self.tokens["worker"],claims[0])
        _,q,c=self.reopen()
        self.assertTrue(Worker(q,self.tokens["worker"],c).run_once())
        pending=q.pending(self.tokens["reviewer"],tid)
        with self.assertRaises(PermissionError):
            q.review(self.tokens["requester"],tid,pending["call_id"],pending["binding"],True)
        q.review(self.tokens["reviewer"],tid,pending["call_id"],pending["binding"],True)
        _,q,c=self.reopen()
        self.assertTrue(Worker(q,self.tokens["worker"],c).run_once())
        self.assertEqual(q.get(self.tokens["requester"],tid)["calls_used"],1)
        self.assertEqual(q.result(self.tokens["requester"],tid,pending["call_id"])["total"],1)
        execution=q.execution(self.tokens["requester"],tid)
        self.assertEqual(execution["usage"]["model_calls"],3)
        self.assertTrue(all(isinstance(x["created_at"],str) for x in execution["trace"]))
        self.assertEqual(self.plane.session(self.tokens["requester"]).list_tasks()[0].id,tid)

    def test_quant_rejection_and_revocation_preserve_budget_and_tenant_isolation(self):
        from harness_service.worker import Worker
        task=self.queue.submit(self.tokens["requester"],"quant",self.spec("quant"))
        Worker(self.queue,self.tokens["worker"],self.catalog).run_once()
        pending=self.queue.pending(self.tokens["reviewer"],task["id"])
        self.queue.review(self.tokens["reviewer"],task["id"],pending["call_id"],pending["binding"],False)
        Worker(self.queue,self.tokens["worker"],self.catalog).run_once()
        self.assertEqual(self.queue.get(self.tokens["requester"],task["id"])["calls_used"],0)
        self.plane.provision_tenant("other")
        outsider=self.plane.issue_principal("other","auditor","auditor",grants={("quant","1.0.0"):["quant_metrics"]})
        with self.assertRaises(PermissionError):
            self.queue.get(outsider,task["id"])
        task=self.queue.submit(self.tokens["requester"],"revoked",self.spec())
        Worker(self.queue,self.tokens["worker"],self.catalog).run_once()
        pending=self.queue.pending(self.tokens["reviewer"],task["id"])
        self.queue.review(self.tokens["reviewer"],task["id"],pending["call_id"],pending["binding"],True)
        self.plane.revoke_principal("demo","reviewer")
        self.assertIsNone(self.queue.claim(self.tokens["worker"]))
        self.assertEqual(self.queue.get(self.tokens["requester"],task["id"])["calls_used"],0)

    def test_missing_schema_and_failed_nested_provision_are_fail_closed(self):
        from harness_core.storage import PostgresBackend
        with self.assertRaises(ValueError):
            open_demo(backend=PostgresBackend(self.dsn,schema=self.schema+"_missing"))
        with self.assertRaisesRegex(RuntimeError,"abort"):
            with self.plane._store._tx():
                self.plane.provision_tenant("rollback")
                raise RuntimeError("abort")
        self.reopen()[0].provision_tenant("rollback")

    def test_atomic_submit_rollback_and_retry(self):
        with patch("harness_service.queue.ExecutionLedger._pin",side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError,"injected"):
                self.queue.submit(self.tokens["requester"],"atomic-failure",self.spec())
        self.assertEqual(self.queue.list(self.tokens["requester"]),[])
        self.assertEqual(self.plane.session(self.tokens["requester"]).list_tasks(),[])
        task=self.queue.submit(self.tokens["requester"],"atomic-failure",self.spec())
        self.assertEqual(self.queue.metrics(self.tokens["auditor"])["ready"],1)
        self.assertEqual(self.queue.list(self.tokens["requester"])[0]["id"],task["id"])

    @unittest.skipUnless(importlib.util.find_spec("deepagents"),"requires optional Deep Agents dependencies")
    def test_real_graph_with_postgres_ledger_and_local_checkpoint(self):
        from langchain_core.messages import AIMessage
        from harness_core.adapters.deep_agents import BudgetedDeepHarnessAgent
        from harness_core.execution import RunPolicy
        from harness_service.queue import ServiceProfile, RelationalTaskQueue
        from harness_service.worker import AdapterCatalog, Worker
        from test_deep_agent import model
        profile=ServiceProfile("graph",RunPolicy(route="graph-offline",adapter="deep-agents"),
                               "worker","reviewer",("demo",))
        q=RelationalTaskQueue(self.plane,[profile])
        task=q.submit(self.tokens["requester"],"graph",{**self.spec("quant"),"profile":"graph"})
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint=Path(tmp)/"graph.sqlite"
            c=AdapterCatalog()
            c.register("graph-offline","deep-agents",lambda session,policy,_:BudgetedDeepHarnessAgent(
                session,checkpoint,model(AIMessage(content="",tool_calls=[{
                    "name":"quant_metrics","args":{"arguments":{}},"id":"q-call","type":"tool_call"}])),policy))
            self.assertTrue(Worker(q,self.tokens["worker"],c).run_once())
            self.assertEqual(q.get(self.tokens["requester"],task["id"])["queue"],"parked")
            # New control-plane connection and graph adapter share the existing
            # PostgreSQL ledger and this explicitly local checkpoint file.
            plane,_,_=self.reopen()
            q=RelationalTaskQueue(plane,[profile])
            pending=q.pending(self.tokens["reviewer"],task["id"])
            q.review(self.tokens["reviewer"],task["id"],pending["call_id"],pending["binding"],True)
            c=AdapterCatalog()
            c.register("graph-offline","deep-agents",lambda session,policy,_:BudgetedDeepHarnessAgent(
                session,checkpoint,model(AIMessage(content="Reviewed graph completed")),policy))
            self.assertTrue(Worker(q,self.tokens["worker"],c).run_once())
            done=q.get(self.tokens["requester"],task["id"])
            self.assertEqual((done["status"],done["calls_used"]),("succeeded",1))
            self.assertEqual(q.execution(self.tokens["requester"],task["id"])["usage"]["model_calls"],2)

    def test_budget_large_integer_and_reserved_attempt_recovery(self):
        from harness_core.execution import ExecutionLedger, RunPolicy
        from harness_service.queue import ServiceProfile, RelationalTaskQueue
        policy=RunPolicy(route="offline-demo-v1",adapter="structured",max_cost_micros=10**12,
                         input_micros_per_1k=10**9,output_micros_per_1k=10**9,max_output_tokens=100000)
        q=RelationalTaskQueue(self.plane,[ServiceProfile("demo",policy,"worker","reviewer",("demo",))])
        task=q.submit(self.tokens["requester"],"budget",self.spec())
        claim=q.claim(self.tokens["worker"])
        worker=self.plane.session(self.tokens["worker"])
        worker.claim(task["id"],"created",execution_policy=claim.policy)
        ledger=ExecutionLedger(worker)
        attempt,_=ledger.reserve(task["id"],policy,{"test":"reserve"})
        self.assertGreater(ledger.snapshot(task["id"])["usage"]["reserved_cost_micros"],2**31)
        q.recover_claim("demo",task["id"],confirmed_stopped=True)
        self.assertEqual(q.get(self.tokens["requester"],task["id"])["queue"],"blocked")
        self.assertEqual(ledger.snapshot(task["id"])["trace"][0]["id"],attempt)
