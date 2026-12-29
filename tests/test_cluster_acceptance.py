"""H3b-10 independent process and tenant-scoped telemetry contracts."""
import os
import unittest
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest

class TelemetryContracts:
    setUp=LeaseContracts.setUp
    task=LeaseContracts.task
    reopened=LeaseContracts.reopened
    catalog=LeaseContracts.catalog
    def test_prometheus_auditor_metrics_and_unknown_usage(self):
        from harness_service.worker import Worker
        from harness_service.observability import prometheus_text
        task=self.task()
        worker=Worker(self.queue,self.tokens["worker"],self.catalog())
        self.assertTrue(worker.run_once())
        report=self.queue.operations(self.tokens["auditor"])
        self.assertEqual(report["model_usage"]["unreported_attempts"],2)
        self.assertEqual(report["model_usage"]["reported_attempts"],0)
        metrics=prometheus_text(report).decode()
        self.assertIn('harness_queue_jobs{state="parked"} 1',metrics)
        self.assertIn('harness_model_usage_unreported_attempts 2',metrics)
        self.assertNotIn(task["id"],metrics)
        self.assertNotIn("alpha",metrics)
        from harness_service.http import make_server
        from threading import Thread
        from urllib.request import Request,urlopen
        from urllib.error import HTTPError
        with make_server(self.queue,port=0) as server:
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                url=f"http://127.0.0.1:{server.server_port}/v1/metrics/prometheus"
                with urlopen(Request(url,headers={"Authorization":"Bearer "+self.tokens["auditor"]})) as res:
                    self.assertTrue(res.headers["Content-Type"].startswith("text/plain"))
                    self.assertIn(b"harness_queue_jobs",res.read())
                with self.assertRaises(HTTPError) as err:
                    urlopen(Request(url,headers={"Authorization":"Bearer "+self.tokens["requester"]}))
                self.assertEqual(err.exception.code,403)
                err.exception.close()
            finally:
                server.shutdown();thread.join()

class SQLiteTelemetryTest(TelemetryContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane

@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL")
class PostgresTelemetryTest(TelemetryContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane

del SQLiteLeaseTest,PostgresLeaseTest

class ClusterAcceptanceTest(unittest.TestCase):
    def check(self,report):
        self.assertEqual(report["completed"],12)
        self.assertEqual(report["model_attempts"],36)
        self.assertEqual(report["approved_tools"],6)
        self.assertEqual(report["rejected_tools"],6)
        self.assertEqual(report["tenant_completed"],[6,6])
        self.assertEqual(report["api_failovers"],1)
        self.assertEqual(report["recovered_claims"],1)
        self.assertTrue(report["stale_generation_rejected"])
        self.assertTrue(report["idempotent_replay"])
        self.assertEqual(set(report["plugins"]),{"quant","support","knowledge"})
        self.assertTrue(report["gate_passed"])
        self.assertGreater(report["tasks_per_second"],0)

    def test_sqlite_real_process_acceptance(self):
        from examples.cluster_acceptance import acceptance
        self.check(acceptance(rounds=2,batch=6,workers_per_tenant=2))

    @unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL")
    def test_postgres_real_process_acceptance(self):
        from examples.cluster_acceptance import acceptance
        self.check(acceptance(dsn=os.environ["HARNESS_TEST_POSTGRES_DSN"],rounds=2,batch=6,workers_per_tenant=2))

    def test_gate_threshold_validation(self):
        from examples.cluster_acceptance import acceptance
        with self.assertRaises(ValueError):
            acceptance(rounds=0)
        with self.assertRaises(ValueError):
            acceptance(batch=5)
        with self.assertRaises(ValueError):
            acceptance(max_p95_ms=float("nan"))

    def test_gate_rejects_unachievable_latency(self):
        from examples.cluster_acceptance import acceptance
        report=acceptance(rounds=1,batch=6,max_p95_ms=1)
        self.assertEqual(report["completed"],6)
        self.assertFalse(report["gate_passed"])

    def test_duration_cap_fails_closed(self):
        from examples.cluster_acceptance import acceptance
        report=acceptance(rounds=1,batch=6,duration_seconds=60)
        self.assertFalse(report["duration_met"])
        self.assertFalse(report["gate_passed"])
        self.assertEqual(report["rounds_completed"],1)

    def test_duration_configuration_validation(self):
        from examples.cluster_acceptance import acceptance
        for kwargs in ({"duration_seconds":0},{"round_interval_seconds":1},
                       {"duration_seconds":10,"round_interval_seconds":-1},
                       {"rounds":10000,"batch":96}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                acceptance(**kwargs)
