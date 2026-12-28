"""H3b-4 runtime guardrails and tenant-scoped observations on both engines."""
from io import StringIO
import json
import os
from threading import Event, Lock, Thread
import unittest
from unittest.mock import patch

from harness_core.execution import ExecutionLedger, ModelReply
from harness_core.storage import StorageUnavailable
from harness_service.queue import RelationalTaskQueue
from harness_service.worker import Worker
from harness_service.observability import JsonEvents
from test_leases import SQLiteLeaseTest, PostgresLeaseTest


class OperationsContracts:
    def setUp(self):
        self.fixture.setUp(self)

    def test_durable_operations_snapshot_is_auditor_and_tenant_scoped(self):
        tid=self.task()["id"]
        Worker(self.queue,self.tokens["worker"],self.catalog()).run_once()
        report=self.reopened().operations(self.tokens["auditor"])
        self.assertEqual(report["queue"]["parked"],1)
        self.assertEqual(report["leases"]["enrolled"],1)
        self.assertEqual(report["model_attempts"]["succeeded"],2)
        self.assertEqual(report["model_latency_ms"]["count"],2)
        self.assertEqual(report["model_attempts"]["reserved"],0)
        self.assertNotIn(tid,json.dumps(report))
        self.assertNotIn(self.tokens["auditor"],json.dumps(report))
        for role in ("requester","worker","reviewer"):
            with self.assertRaises(PermissionError):
                self.queue.operations(self.tokens[role])
        self.plane.provision_tenant("beta")
        beta=self.plane.issue_principal("beta","auditor","auditor",grants={})
        foreign=self.queue.operations(beta)
        self.assertEqual(sum(foreign["queue"].values()),0)
        self.assertEqual(sum(foreign["model_attempts"].values()),0)
        self.assertEqual(foreign["leases"]["enrolled"],0)
        tid2=self.task("second")["id"]
        claim=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],claim)
        runtime.claim(tid2,"created",execution_policy=self.policy)
        ExecutionLedger(runtime).reserve(tid2,self.policy,{"test":"unknown"})
        self.expire(tid2)
        report=self.queue.operations(self.tokens["auditor"])
        self.assertEqual(report["leases"]["expired_claims"],1)
        self.assertEqual(report["model_attempts"]["reserved"],1)
        self.assertEqual(report["queue"]["claimed"],1)
        self.assertEqual(self.queue.metrics(self.tokens["auditor"]),report["queue"])

    def test_bounded_claim_scan_blocks_bad_candidates_then_progresses(self):
        ids=[self.task(str(i))["id"] for i in range(3)]
        with self.plane._store._tx() as db:
            for tid in ids[:2]:
                db.execute("UPDATE harness_tasks SET status='cancelled' WHERE id=?",(tid,))
        with patch("harness_service.queue.CLAIM_SCAN_LIMIT",2):
            self.assertIsNone(self.queue.claim(self.tokens["worker"]))
            self.assertEqual(self.queue.operations(self.tokens["auditor"])["blocked_reasons"]["state_conflict"],2)
            self.assertEqual(self.queue.claim(self.tokens["worker"]).task_id,ids[2])

    def test_parallel_worker_is_bounded_drains_and_stops_claiming(self):
        ready,release,stop=Event(),Event(),Event()
        lock=Lock()
        active=peak=entered=0
        class Provider:
            route="lease-test"
            def generate(_,request,*,max_output_tokens):
                nonlocal active,peak,entered
                if not request["plan"]:
                    with lock:
                        active+=1
                        entered+=1
                        peak=max(peak,active)
                        if entered==2:
                            ready.set()
                    try:
                        if not release.wait(10):
                            raise RuntimeError("test deadline")
                    finally:
                        with lock:
                            active-=1
                    return ModelReply({"kind":"plan","steps":["Analyze"]})
                return ModelReply({"kind":"final","answer":"complete"})
        for i in range(4):
            self.task("parallel-"+str(i))
        stream=StringIO()
        runner=Worker(self.queue,self.tokens["worker"],self.catalog(Provider()),events=JsonEvents(stream))
        failures=[]
        def serve():
            try:
                runner.serve(poll_seconds=.05,stop=stop.is_set,concurrency=2)
            except BaseException as exc:
                failures.append(exc)
        thread=Thread(target=serve)
        thread.start()
        try:
            self.assertTrue(ready.wait(10))
            report=self.queue.operations(self.tokens["auditor"])
            self.assertEqual((report["queue"]["claimed"],report["queue"]["ready"]),(2,2))
        finally:
            stop.set()
            release.set()
            thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures,[])
        self.assertEqual(peak,2)
        self.assertEqual(self.queue.metrics(self.tokens["auditor"])["done"],2)
        events=[json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(sum(e["event"]=="worker_claimed" for e in events),2)
        self.assertEqual(sum(e["event"]=="worker_settled" for e in events),2)
        self.assertNotIn(self.tokens["worker"],stream.getvalue())

    def test_storage_fault_during_adapter_leaves_running_claim(self):
        from harness_core.adapters.structured import StructuredAgent
        tid=self.task()["id"]
        runner=Worker(self.queue,self.tokens["worker"],self.catalog())
        with patch.object(StructuredAgent,"_apply",side_effect=StorageUnavailable("unknown commit")):
            with self.assertRaises(StorageUnavailable):
                runner.run_once()
        view=self.queue.get(self.tokens["requester"],tid)
        self.assertEqual((view["queue"],view["status"]),("claimed","running"))
        self.assertEqual(self.queue.operations(self.tokens["auditor"])["model_attempts"]["succeeded"],1)
        self.expire(tid)
        Worker(self.reopened(),self.tokens["worker"],self.catalog()).run_once()
        self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"parked")

    def test_uncertain_settle_not_retried_and_recovery_preserves_state(self):
        tid=self.task()["id"]
        stream=StringIO()
        runner=Worker(self.queue,self.tokens["worker"],self.catalog(),events=JsonEvents(stream))
        with patch.object(self.queue,"settle",side_effect=StorageUnavailable("sensitive-dsn")) as settle:
            with self.assertRaises(StorageUnavailable):
                runner.run_once()
            self.assertEqual(settle.call_count,1)
        self.assertNotIn("sensitive-dsn",stream.getvalue())
        self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"claimed")
        self.expire(tid)
        self.assertTrue(Worker(self.reopened(),self.tokens["worker"],self.catalog()).run_once())
        self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"parked")
        self.assertEqual(self.queue.operations(self.tokens["auditor"])["model_attempts"]["succeeded"],2)

    def test_http_live_ready_and_sanitized_events(self):
        import http.client
        from harness_service.http import make_server
        from contextlib import contextmanager
        stream=StringIO()
        server=make_server(self.queue,"127.0.0.1",0,events=JsonEvents(stream),max_connections=4)
        thread=Thread(target=server.serve_forever,daemon=True)
        thread.start()
        def request(path,token=None):
            c=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
            try:
                c.request("GET",path,headers={"Authorization":"Bearer "+token} if token else {})
                r=c.getresponse()
                return r.status,json.loads(r.read()),r.getheader("X-Request-ID")
            finally:
                c.close()
        try:
            self.assertEqual(request("/livez")[:2],(200,{"status":"alive"}))
            self.assertEqual(request("/readyz")[:2],(200,{"status":"ok"}))
            self.assertEqual(request("/v1/operations")[0],401)
            self.assertEqual(request("/v1/operations",self.tokens["requester"])[0],403)
            status,report,request_id=request("/v1/operations",self.tokens["auditor"])
            self.assertEqual(status,200)
            self.assertEqual(report["queue"]["ready"],0)
            self.assertIsNotNone(request_id)
            self.assertEqual(request("/not-found-secret",self.tokens["auditor"])[0],404)
            @contextmanager
            def unavailable(**kwargs):
                raise StorageUnavailable("dsn-secret")
                yield
            with patch.object(self.plane._store._backend,"transaction",unavailable):
                self.assertEqual(request("/livez")[0],200)
                self.assertEqual(request("/readyz")[0],503)
                self.assertEqual(request("/healthz")[0],503)
            lines=[json.loads(line) for line in stream.getvalue().splitlines()]
            self.assertTrue(any(e["request_id"]==request_id for e in lines if e["event"]=="http_request"))
            for secret in (self.tokens["auditor"],"not-found-secret","dsn-secret"):
                self.assertNotIn(secret,stream.getvalue())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)


class SQLiteOperationsTest(OperationsContracts,unittest.TestCase):
    fixture=SQLiteLeaseTest
    open_plane=SQLiteLeaseTest.open_plane
    task=SQLiteLeaseTest.task
    expire=SQLiteLeaseTest.expire
    reopened=SQLiteLeaseTest.reopened
    catalog=SQLiteLeaseTest.catalog


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL DSN")
class PostgresOperationsTest(OperationsContracts,unittest.TestCase):
    fixture=PostgresLeaseTest
    open_plane=PostgresLeaseTest.open_plane
    task=PostgresLeaseTest.task
    expire=PostgresLeaseTest.expire
    reopened=PostgresLeaseTest.reopened
    catalog=PostgresLeaseTest.catalog


del SQLiteLeaseTest,PostgresLeaseTest


class WorkerResilienceTest(unittest.TestCase):
    def test_poll_backoff_storage_failure_and_recovery_without_raw_errors(self):
        stop=Event()
        class Queue:
            calls=0
            def claim(self,token):
                self.calls+=1
                if self.calls==1:
                    raise StorageUnavailable("secret-connection")
                stop.set()
                return None
        q=Queue()
        stream=StringIO()
        runner=Worker(q,"secret-token",None,events=JsonEvents(stream))
        runner.serve(poll_seconds=.05,stop=stop.is_set)
        self.assertEqual(q.calls,2)
        events=[json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertTrue(any(e["event"]=="worker_storage_backoff" for e in events))
        self.assertNotIn("secret-",stream.getvalue())
        for size in (0,17,True):
            with self.assertRaises(ValueError):
                runner.serve(stop=stop.is_set,concurrency=size)

    def test_sqlite_driver_operational_error_is_sanitized(self):
        from harness_core.storage import SQLiteBackend
        import sqlite3
        with patch("harness_core.storage.sqlite3.connect",side_effect=sqlite3.OperationalError("sensitive file")):
            with self.assertRaises(StorageUnavailable) as error:
                with SQLiteBackend("unused.sqlite").transaction():
                    pass
        self.assertNotIn("sensitive file",str(error.exception))

    def test_http_connection_limit_rejects_excess_request(self):
        import http.client
        import socket
        from harness_service.http import make_server
        stream=StringIO()
        server=make_server(None,"127.0.0.1",0,events=JsonEvents(stream),max_connections=1)
        acquired=Event()
        original=server.process_request_thread
        def marked(*args):
            acquired.set()
            return original(*args)
        server.process_request_thread=marked
        thread=Thread(target=server.serve_forever,daemon=True)
        thread.start()
        peer=None
        client=None
        try:
            peer=socket.create_connection(("127.0.0.1",server.server_port),timeout=3)
            # Occupy the sole slot with an incomplete HTTP request.
            peer.sendall(b"GET /livez HTTP/1.0\r\n")
            self.assertTrue(acquired.wait(3))
            client=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            client.request("GET","/livez")
            response=client.getresponse()
            self.assertEqual(response.status,503)
            self.assertEqual(json.loads(response.read()),{"error":"busy"})
            self.assertIsNotNone(response.getheader("X-Request-ID"))
        finally:
            if client is not None:
                client.close()
            if peer is not None:
                peer.close()
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_logging_failure_does_not_break_control_flow(self):
        class BrokenStream:
            def write(self,raw):
                raise OSError("sink failed")
        JsonEvents(BrokenStream()).worker("worker_storage_backoff",delay_ms=100)
