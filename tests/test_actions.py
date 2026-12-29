"""Independent writing capabilities: dual-backend durable approval/outbox contracts."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest


class ActionContracts:
    setUp=LeaseContracts.setUp
    def setup_actions(self):
        from harness_core.actions import ActionSpec, ActionService
        from harness_core.contracts import Field
        class Adapter:
            def __init__(self):
                self.applied={}
                self.fail=False
                self.calls=0
            def execute(self,key,tenant,args,*,parent):
                self.calls+=1
                self.applied[key]={"receipt":key}
                if self.fail:
                    raise RuntimeError("sensitive raw failure")
                return self.applied[key]
            def lookup(self,key,tenant,args,*,parent):
                return self.applied.get(key)
        self.adapter=Adapter()
        self.spec_action=ActionSpec("support","1.0.0","label",(Field("ticket","string"),),"fixture-v1",self.adapter)
        self.undo=ActionSpec("support","1.0.0","unlabel",(Field("ticket","string"),),"fixture-v1",self.adapter,compensates="label")
        self.actions=ActionService(self.plane,[self.spec_action,self.undo])
        for spec in (self.spec_action,self.undo):
            self.actions.configure("alpha",spec.key,requester="requester",reviewer="reviewer",worker="worker",max_open=3,lease_seconds=3)
        self.t=self.tokens
    def submit(self,key="key",**kwargs):
        return self.actions.submit(self.t["requester"],key,self.spec_action.key,{"ticket":"T1"},**kwargs)
    def approve(self,view,approve=True):
        return self.actions.review(self.t["reviewer"],view["id"],view["binding"],approve)
    def test_approval_idempotency_concurrency_and_compensation(self):
        self.setup_actions()
        view=self.submit()
        self.assertEqual(view["state"],"pending")
        self.assertEqual(self.submit()["id"],view["id"])
        with self.assertRaises(ValueError):
            self.actions.submit(self.t["requester"],"key",self.spec_action.key,{"ticket":"T2"})
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        with self.assertRaises(PermissionError):
            self.actions.review(self.t["requester"],view["id"],view["binding"],True)
        with self.assertRaises(ValueError):
            self.actions.review(self.t["reviewer"],view["id"],"0"*64,True)
        other=self.submit("other")
        self.assertNotEqual(view["binding"],other["binding"])
        with self.assertRaises(ValueError):
            self.actions.review(self.t["reviewer"],other["id"],view["binding"],True)
        self.approve(other,False)
        self.approve(view)
        self.approve(view) # exact decision replay, even after dispatch
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims=[c for c in pool.map(lambda _: self.actions.claim(self.t["worker"]),range(4)) if c]
        self.assertEqual(len(claims),1)
        self.assertEqual(self.adapter.calls,0)
        claim=claims[0]
        receipt=self.adapter.execute(claim.id,claim.tenant,claim.arguments,parent=claim.parent)
        self.actions.settle(self.t["worker"],claim,receipt)
        self.assertEqual(self.actions.get(self.t["requester"],view["id"])["state"],"succeeded")
        self.approve(view)
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        comp=self.actions.compensate(self.t["requester"],"undo",view["id"],self.undo.key)
        self.assertEqual(comp["state"],"pending")
        self.assertEqual(comp["parent"],view["id"])
        self.assertEqual(comp["arguments"],{"ticket":"T1"})
        self.approve(comp)
        self.assertTrue(self.actions.run_once(self.t["worker"]))
        self.assertEqual(self.actions.get(self.t["requester"],comp["id"])["state"],"succeeded")
        self.assertEqual(self.adapter.calls,2)

    def test_ambiguous_external_result_never_redispatched(self):
        self.setup_actions()
        view=self.submit();self.approve(view)
        self.adapter.fail=True
        self.assertTrue(self.actions.run_once(self.t["worker"]))
        self.assertEqual(self.actions.get(self.t["requester"],view["id"])["state"],"uncertain")
        self.assertFalse(self.actions.run_once(self.t["worker"]))
        with self.assertRaises(ValueError):
            self.actions.reconcile("alpha",view["id"],confirmed_stopped=False)
        self.assertEqual(self.actions.reconcile("alpha",view["id"],confirmed_stopped=True)["state"],"succeeded")
        self.assertEqual(self.adapter.calls,1)

    def test_expired_claim_and_unknown_lookup_remain_uncertain(self):
        self.setup_actions()
        view=self.submit();self.approve(view)
        claim=self.actions.claim(self.t["worker"])
        with self.plane._store._tx() as db:
            db.execute("UPDATE action_outbox SET deadline_ms=0 WHERE id=?",(view["id"],))
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        with self.assertRaises(PermissionError):
            self.actions.settle(self.t["worker"],claim,{"receipt":"fake"})
        self.assertEqual(self.actions.reconcile("alpha",view["id"],confirmed_stopped=True)["state"],"uncertain")
        self.assertEqual(self.adapter.calls,0)

    def test_permissions_rejection_revocation_and_pin(self):
        from dataclasses import replace
        from harness_core.actions import ActionService
        self.setup_actions()
        self.plane.provision_tenant("beta")
        other=self.plane.issue_principal("beta","requester","requester",grants={})
        view=self.submit()
        with self.assertRaises(PermissionError):
            self.actions.get(other,view["id"])
        with self.assertRaises(PermissionError):
            self.actions.submit(other,"key",self.spec_action.key,{"ticket":"T1"})
        self.approve(view,False)
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        self.assertEqual(self.actions.get(self.t["requester"],view["id"])["state"],"rejected")
        self.assertNotIn("arguments",self.actions.get(self.t["auditor"],view["id"]))
        changed=ActionService(self.plane,[replace(self.spec_action,revision="different")])
        with self.assertRaises(ValueError):
            changed.submit(self.t["requester"],"new",self.spec_action.key,{"ticket":"T1"})
        view=self.submit("new");self.approve(view)
        self.plane.revoke_principal("alpha","reviewer")
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        self.assertEqual(self.adapter.calls,0)

    def test_cancel_disable_quota_and_action_metrics(self):
        from harness_service.observability import prometheus_text
        self.setup_actions()
        a,b,c=[self.submit(k) for k in ("1","2","3")]
        with self.assertRaises(ValueError): self.submit("4")
        self.approve(a)
        self.actions.set_enabled("alpha",self.spec_action.key,False)
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        self.assertEqual(self.actions.cancel(self.t["requester"],a["id"])["state"],"cancelled")
        self.actions.set_enabled("alpha",self.spec_action.key,True)
        d=self.submit("4");self.approve(d)
        claim=self.actions.claim(self.t["worker"])
        with self.assertRaises(ValueError):
            self.actions.cancel(self.t["requester"],d["id"])
        self.actions.settle(self.t["worker"],claim,None)
        report=self.queue.operations(self.t["auditor"])
        self.assertEqual(report["actions"]["uncertain"],1)
        self.assertEqual(report["actions"]["cancelled"],1)
        self.assertIn(b'harness_actions{state="uncertain"} 1',prometheus_text(report))
        audit=self.plane.session(self.t["auditor"]).audit_page(limit=100)
        self.assertTrue(any(e["action_id"]==d["id"] and e["action"]=="action_uncertain" for e in audit["events"]))

    def test_upgrade_v6(self):
        self.setup_actions()
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE action_outbox")
            db.execute("DROP TABLE action_policies")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=6))")
            db.execute("INSERT INTO control_mode VALUES(6)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        plane=self.open_plane(upgrade=True)
        with plane._store._tx() as db:
            self.assertIn("action_outbox",db.tables())
            self.assertEqual(db.execute("SELECT version FROM control_mode").fetchone()["version"],7)


class SQLiteActionTest(ActionContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane

@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL")
class PostgresActionTest(ActionContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane

del SQLiteLeaseTest,PostgresLeaseTest

class ActionProcessTest(unittest.TestCase):
    def test_real_api_worker_crash_external_commit_and_reconciliation(self):
        from examples.action_demo import acceptance
        report=acceptance()
        self.assertEqual(report["external_effects"],4)
        self.assertEqual(report["duplicate_effects"],0)
        self.assertEqual(report["reconciled"],1)
        self.assertEqual(report["compensated"],1)
