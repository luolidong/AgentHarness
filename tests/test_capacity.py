"""Reproducible synthetic workload on the reference service, not live models."""
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from harness_core.storage import SQLiteBackend, PostgresBackend
from examples.capacity_benchmark import benchmark


class CapacityContract:
    def test_multi_tenant_mixed_business_and_decision_workload(self):
        result=benchmark(self.backend(),tasks=8,workers=3,tenants=2)
        self.assertEqual(result["completed"],8)
        self.assertEqual(result["approved_tools"],4)
        self.assertEqual(result["rejected_tools"],4)
        self.assertEqual(result["model_attempts"],24)
        self.assertEqual(result["worker_job_latency_ms"]["count"],16)
        self.assertEqual(result["tenant_completed"],[4,4])
        self.assertGreater(result["tasks_per_second"],0)
        self.assertGreaterEqual(result["worker_job_latency_ms"]["p95"],result["worker_job_latency_ms"]["p50"])


class SQLiteCapacityTest(CapacityContract,unittest.TestCase):
    def backend(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return SQLiteBackend(Path(tmp.name)/"bench.sqlite")


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL DSN")
class PostgresCapacityTest(CapacityContract,unittest.TestCase):
    def backend(self):
        import psycopg
        from psycopg import sql
        dsn=os.environ["HARNESS_TEST_POSTGRES_DSN"]
        schema="qh_bench_"+uuid4().hex
        def cleanup():
            with psycopg.connect(dsn,autocommit=True) as db:
                db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        self.addCleanup(cleanup)
        backend=PostgresBackend(dsn,schema=schema,pool_size=4)
        self.addCleanup(backend.close)
        return backend
