"""Persistent model admission controls share the task and fence transaction."""
from concurrent.futures import ThreadPoolExecutor
import time
import os
import unittest

from test_admission import AdmissionContracts
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest
from harness_core.execution import ExecutionLedger, ModelGateway
from harness_service.queue import RelationalTaskQueue


class RouteGuardContracts:
    setUp=LeaseContracts.setUp
    both_tenants=AdmissionContracts.both_tenants

    def start(self, key, queue=None, tokens=None):
        q=queue or self.queue
        tokens=tokens or self.tokens
        tid=q.submit(tokens["requester"],key,self.spec)["id"]
        claim=q.claim(tokens["worker"])
        self.assertEqual(claim.task_id,tid)
        runtime=q.session(tokens["worker"],claim)
        runtime.claim(tid,"created",execution_policy=self.policy)
        return tid,ExecutionLedger(runtime)

    def test_persistent_rate_limit_including_unknown_calls_and_tenant_isolation(self):
        beta=self.both_tenants()
        self.plane.configure_route_guard("alpha","lease-test",max_calls_per_minute=2)
        q2=RelationalTaskQueue(self.open_plane(),[self.profile])
        a=[self.start(str(i),q2 if i%2 else self.queue) for i in range(4)]
        b=self.start("beta",tokens=beta)
        def reserve(pair):
            tid,ledger=pair
            try:
                ledger.reserve(tid,self.policy,{"value":"fixture"})
            except PermissionError:
                return False
            return True
        with ThreadPoolExecutor(max_workers=4) as pool:
            result=list(pool.map(reserve,a))
        self.assertEqual(sum(result),2)
        self.assertTrue(reserve(b))
        self.assertEqual(sum(ledger.snapshot(tid)["usage"]["model_calls"] for tid,ledger in a),2)
        # Reconfiguration must not reset persisted reservations.
        q2.plane.configure_route_guard("alpha","lease-test",max_calls_per_minute=2)
        denied=next(pair for pair,allowed in zip(a,result) if not allowed)
        self.assertFalse(reserve(denied))
        with self.plane._store._tx() as db:
            db.execute("UPDATE execution_route_events SET reserved_ms=0 WHERE tenant='alpha'")
        self.assertTrue(reserve(denied))

    def test_sliding_failure_breaker_and_accounted_soft_deadline(self):
        tid,ledger=self.start("deadline")
        self.plane.configure_route_guard("alpha","lease-test",failure_threshold=1,cooldown_seconds=60,max_latency_ms=10)
        def late():
            time.sleep(.025)
            return "late",{"value":1},11,5
        with self.assertRaisesRegex(RuntimeError,"deadline"):
            ModelGateway(ledger,self.policy).call(tid,{"model":"fixture"},late)
        trace=ledger.snapshot(tid)["trace"]
        self.assertEqual((trace[0]["status"],trace[0]["reported_input"],trace[0]["reported_output"]),("failed",11,5))
        q2=RelationalTaskQueue(self.open_plane(),[self.profile])
        other,new=self.start("other",q2)
        with self.assertRaisesRegex(PermissionError,"circuit"):
            new.reserve(other,self.policy,{"model":"fixture"})
        self.assertEqual(new.snapshot(other)["usage"]["model_calls"],0)
        with self.plane._store._tx() as db:
            db.execute("UPDATE execution_route_events SET settled_ms=0 WHERE tenant='alpha'")
        attempt,_=new.reserve(other,self.policy,{"model":"fixture"})
        # Reservation pins the deadline even if Host policy changes mid-call.
        self.plane.configure_route_guard("alpha","lease-test")
        self.assertEqual(new.settle(other,self.policy,attempt,"succeeded",20,input_tokens=12,output_tokens=4),"failed")

    def test_configuration_validation_and_host_only(self):
        for args in ({"max_calls_per_minute":True},{"failure_threshold":-1},
                     {"max_latency_ms":600001},{"cooldown_seconds":0}):
            with self.assertRaises(ValueError):
                self.plane.configure_route_guard("alpha","lease-test",**args)
        with self.assertRaises(ValueError):
            self.plane.configure_route_guard("absent","lease-test")
        with self.assertRaises(ValueError):
            self.plane.configure_route_guard("alpha","invalid route")
        def scoped(db,p):
            with self.assertRaises(PermissionError):
                self.plane.configure_route_guard("alpha","lease-test",max_calls_per_minute=1)
        self.plane.session(self.tokens["auditor"])._op("test_scoped_guard",scoped)


class SQLiteRouteGuardTest(RouteGuardContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresRouteGuardTest(RouteGuardContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane


del SQLiteLeaseTest, PostgresLeaseTest
