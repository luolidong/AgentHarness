"""Cross-tenant transaction isolation and persistent scheduler capacity."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest
from harness_service.queue import RelationalTaskQueue


class AdmissionContracts:
    setUp = LeaseContracts.setUp

    def both_tenants(self):
        self.plane.provision_tenant("beta")
        beta={r:self.plane.issue_principal("beta",r,r,grants={("support","1.0.0"):["support_counts"]})
              for r in self.tokens}
        self.profile=replace(self.profile,tenants=("alpha","beta"))
        self.queue=RelationalTaskQueue(self.plane,[self.profile])
        return beta

    def test_persistent_caps_and_drain_across_workers(self):
        beta=self.both_tenants()
        self.queue.configure_admission(2)
        self.queue.configure_admission(1,tenant="alpha")
        for i in range(3):
            self.queue.submit(self.tokens["requester"],str(i),self.spec)
            self.queue.submit(beta["requester"],str(i),self.spec)
        # Separate repositories, independent transactions, same persistent limits.
        q2=RelationalTaskQueue(self.open_plane(),[self.profile])
        contenders=[(q,t) for q in (self.queue,q2) for t in (self.tokens["worker"],beta["worker"])]
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims=list(pool.map(lambda pair:pair[0].claim(pair[1]),contenders))
        self.assertEqual(sum(c is not None for c in claims),2)
        a=self.queue.metrics(self.tokens["auditor"])["claimed"]
        self.assertLessEqual(a,1)
        self.assertEqual(q2.operations(self.tokens["auditor"])["admission"],{"max_claimed":1})
        self.assertEqual(q2.operations(beta["auditor"])["admission"],{"max_claimed":0})
        # Reducing the limit does not steal live claims; both claims must drain.
        q2.configure_admission(1)
        self.assertIsNone(self.queue.claim(beta["worker"]))
        self.assertIsNone(q2.claim(self.tokens["worker"]))
        for ((_,token),claim) in zip(contenders,claims):
            if claim is not None:
                q2.recover_claim("alpha" if token==self.tokens["worker"] else "beta",
                                 claim.task_id,confirmed_stopped=True)
        self.assertIsNotNone(q2.claim(self.tokens["worker"]))
        self.assertIsNone(self.queue.claim(beta["worker"]))
        q2.configure_admission(0)
        self.assertIsNotNone(self.queue.claim(beta["worker"]))
        self.assertIsNone(q2.claim(self.tokens["worker"]))

    def test_independent_worker_process_cannot_bypass_persisted_limit(self):
        self.queue.configure_admission(1,tenant="alpha")
        # Legacy claims do not expire while the independent process starts.
        q=RelationalTaskQueue(self.plane,[replace(self.profile,lease=None)])
        q.submit(self.tokens["requester"],"first",self.spec)
        q.submit(self.tokens["requester"],"second",self.spec)
        claim=q.claim(self.tokens["worker"])
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            token=root/"worker.token"
            token.write_text(self.tokens["worker"],encoding="utf-8")
            token.chmod(0o600)
            script="""
from pathlib import Path
import sys
from harness_core import ControlPlane,PluginRegistry,PostgresBackend
from harness_plugins.support import support_plugin
from harness_service.queue import RelationalTaskQueue
registry=PluginRegistry();registry.register(support_plugin())
if sys.argv[2]=='sqlite':
    plane=ControlPlane(registry,sys.argv[3])
else:
    plane=ControlPlane(registry,backend=PostgresBackend(Path(sys.argv[3]).read_text(),schema=sys.argv[4]))
queue=RelationalTaskQueue(plane,[])
print('limited' if queue.claim(Path(sys.argv[1]).read_text()) is None else 'claimed')
"""
            result=subprocess.run([sys.executable,"-c",script,str(token),*self.child_flags(root)],
                                  capture_output=True,text=True,timeout=15,check=True)
            self.assertEqual(result.stdout.strip(),"limited")
        self.assertEqual(q.metrics(self.tokens["auditor"])["claimed"],1)
        q.recover_claim("alpha",claim.task_id,confirmed_stopped=True)
        self.assertIsNotNone(q.claim(self.tokens["worker"]))

    def test_expired_claim_recovered_before_admission_check(self):
        self.queue.configure_admission(1,tenant="alpha")
        self.queue.configure_admission(1)
        self.queue.submit(self.tokens["requester"],"a",self.spec)
        claim=self.queue.claim(self.tokens["worker"])
        with self.plane._store._tx() as db:
            db.execute("UPDATE control_fences SET expires_ms=0 WHERE task_id=?",(claim.task_id,))
        again=self.queue.claim(self.tokens["worker"])
        self.assertEqual(again.task_id,claim.task_id)
        self.assertEqual(again.fence.generation,claim.fence.generation+1)

    def test_validation_and_scoped_transactions_cannot_change_host_policy(self):
        beta=self.both_tenants()
        for bad in (-1,10001,True,1.0):
            with self.assertRaises(ValueError):
                self.queue.configure_admission(bad)
        with self.assertRaises(ValueError):
            self.queue.configure_admission(1,tenant="missing")
        def nested(db,p):
            with self.assertRaises(PermissionError):
                self.queue.configure_admission(1)
            with self.assertRaises(PermissionError):
                self.plane.revoke_principal("beta","worker")
            with self.assertRaises(PermissionError):
                self.queue.metrics(beta["auditor"])
            return self.queue.metrics(self.tokens["auditor"])
        self.plane.session(self.tokens["auditor"])._op("test_scoped",nested)
        self.assertEqual(self.queue.operations(self.tokens["auditor"])["admission"],{"max_claimed":0})
        self.assertEqual(self.queue.metrics(beta["auditor"])["claimed"],0)

    def test_v3_offline_upgrade(self):
        task=self.queue.submit(self.tokens["requester"],"legacy",self.spec)
        claim=self.queue.claim(self.tokens["worker"])
        with self.plane._store._tx() as db:
            db.execute("DROP TABLE execution_route_events")
            db.execute("DROP TABLE execution_route_policies")
            db.execute("DROP TABLE service_tenant_admission")
            db.execute("DROP TABLE service_admission")
            db.execute("DROP TABLE control_mode")
            db.execute("CREATE TABLE control_mode(version INTEGER PRIMARY KEY CHECK(version=3))")
            db.execute("INSERT INTO control_mode VALUES(3)")
        with self.assertRaisesRegex(ValueError,"offline"):
            self.open_plane()
        q=RelationalTaskQueue(self.open_plane(upgrade=True),[self.profile])
        self.assertEqual(q.get(self.tokens["requester"],task["id"])["lease"]["generation"],claim.fence.generation)
        self.assertEqual(q.operations(self.tokens["auditor"])["admission"],{"max_claimed":0})
        self.assertEqual(q.metrics(self.tokens["auditor"])["claimed"],1)
        with q.plane._store._tx() as db:
            self.assertEqual(db.execute("SELECT version FROM control_mode").fetchone()["version"],5)


class SQLiteAdmissionTest(AdmissionContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane
    child_flags=SQLiteLeaseTest.child_flags


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresAdmissionTest(AdmissionContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane
    child_flags=PostgresLeaseTest.child_flags

    def test_different_tenant_progress_same_tenant_and_host_exclusion(self):
        beta=self.both_tenants()
        held=Event()
        release=Event()
        def hold(db,p):
            held.set()
            if not release.wait(8):
                raise RuntimeError("test timed out")
        with ThreadPoolExecutor(max_workers=4) as pool:
            first=pool.submit(self.plane.session(self.tokens["auditor"])._op,"test_hold",hold)
            try:
                self.assertTrue(held.wait(3))
                cross=pool.submit(self.queue.metrics,beta["auditor"])
                self.assertEqual(cross.result(timeout=3)["claimed"],0)
                same=pool.submit(self.queue.metrics,self.tokens["auditor"])
                started=Event()
                def admin():
                    started.set()
                    self.plane.revoke_principal("beta","worker")
                host=pool.submit(admin)
                self.assertTrue(started.wait(3))
                # Both are blocked by the tenant/global lock respectively.
                from concurrent.futures import TimeoutError
                for pending in (same,host):
                    with self.assertRaises(TimeoutError):
                        pending.result(timeout=.15)
            finally:
                release.set()
            first.result(timeout=4)
            same.result(timeout=4)
            host.result(timeout=4)
        with self.assertRaises(PermissionError):
            self.queue.claim(beta["worker"])


del SQLiteLeaseTest, PostgresLeaseTest
