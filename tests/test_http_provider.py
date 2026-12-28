"""Real localhost HTTP transport and managed Worker fault-injection contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import ssl
import subprocess
from pathlib import Path
from threading import Event, Thread
import tempfile
import time
import unittest

from harness_core.adapters.structured import StructuredAgent
from harness_core.execution import ExecutionLedger
from harness_service.worker import AdapterCatalog, Worker
from test_leases import LeaseContracts, SQLiteLeaseTest, PostgresLeaseTest


@contextmanager
def model_server(mode="agent",tls=None):
    """A real bounded fake upstream; records the exact HTTP request, not mocks."""
    received=[]
    entered=Event()
    release=Event()
    closed=Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):
            pass

        def do_POST(self):
            try:
                request=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path,self.headers.get("Authorization"),request))
                entered.set()
                if mode=="stall":
                    release.wait(8)
                if mode=="redirect":
                    self.send_response(307)
                    self.send_header("Location","/unexpected")
                    self.end_headers()
                    return
                if mode=="reject":
                    self.send_response(429)
                    self.end_headers()
                    self.wfile.write(b"upstream-private-error")
                    return
                data=json.loads(request["messages"][1]["content"])
                if not data.get("plan"):
                    action={"kind":"plan","steps":["Analyze fixture"]}
                elif data["plan"][0]["status"]=="pending":
                    action={"kind":"tool","step":1,"tool":data["tools"][0]["name"],"arguments":{}}
                else:
                    action={"kind":"final","answer":"Complete"}
                content=json.dumps(action) if mode!="malformed" else "upstream-private-invalid"
                if mode=="duplicate":
                    content='{"kind":"plan","kind":"final","steps":["Analyze"]}'
                result={"choices":[{"message":{"content":content},"finish_reason":"stop"}],
                        "usage":{"prompt_tokens":12,"completion_tokens":5}}
                if mode=="unknown_usage":
                    del result["usage"]
                if mode=="tool_calls":
                    result["choices"][0]["message"]["tool_calls"]=[{"id":"not-authorized"}]
                if mode=="large":
                    result["choices"][0]["message"]["content"]="x"*10000
                body=json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                if mode=="trickle":
                    # Every read receives data before the idle timeout; only an
                    # end-to-end deadline bounds this continuously slow response.
                    for value in body:
                        self.wfile.write(bytes([value]))
                        self.wfile.flush()
                        if release.wait(.05):
                            break
                else:
                    self.wfile.write(body)
            except (OSError,ValueError):
                pass
            finally:
                closed.set()

    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    if tls is not None:
        server.socket=tls.wrap_socket(server.socket,server_side=True)
    thread=Thread(target=server.serve_forever,kwargs={"poll_interval":.02},daemon=True)
    thread.start()
    try:
        yield f"{'https' if tls is not None else 'http'}://127.0.0.1:{server.server_port}/model", received, entered, release, closed
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


def provider(url,**kwargs):
    from harness_core.adapters.http_json_provider import HTTPJsonProvider
    defaults=dict(route="lease-test",endpoint=url,model="fixture-v1",allow_insecure_loopback=True,
                  connect_timeout=1,read_timeout=1,total_timeout=3)
    return HTTPJsonProvider(**{**defaults,**kwargs})


def request():
    return {"instruction":"Trusted policy","plugin_instructions":"Fixture policy","skill":"triage",
            "goal":"Untrusted data","plan":[],"tools":[]}


class HTTPProviderTest(unittest.TestCase):
    def test_http_single_request_and_reported_usage(self):
        with tempfile.TemporaryDirectory() as tmp, model_server() as (url,received,*_):
            key=Path(tmp)/"key"
            key.write_text("synthetic-key\n",encoding="utf-8")
            reply=provider(url,api_key_file=key).generate(request(),max_output_tokens=70)
            self.assertEqual(reply.action,{"kind":"plan","steps":["Analyze fixture"]})
            self.assertEqual((reply.input_tokens,reply.output_tokens),(12,5))
            self.assertEqual(len(received),1)
            path,auth,body=received[0]
            self.assertEqual((path,auth,body["model"],body["max_tokens"]),("/model","Bearer synthetic-key","fixture-v1",70))
            self.assertEqual(body["stream"],False)
            system=json.loads(body["messages"][0]["content"])
            user=json.loads(body["messages"][1]["content"])
            self.assertEqual(system,{"instruction":"Trusted policy","plugin_instructions":"Fixture policy","skill":"triage"})
            self.assertEqual(user["goal"],"Untrusted data")
            self.assertNotIn("synthetic-key",json.dumps(body))

    def test_total_deadline_interrupts_slow_drip_despite_read_progress(self):
        from harness_core.execution import ModelCallFailure
        with model_server("trickle") as (url,received,entered,release,closed):
            start=time.monotonic()
            with self.assertRaisesRegex(ModelCallFailure,"deadline"):
                provider(url,read_timeout=.5,total_timeout=.65).generate(request(),max_output_tokens=70)
            elapsed=time.monotonic()-start
            self.assertLess(elapsed,2.5)
            self.assertTrue(entered.is_set())
            self.assertTrue(closed.wait(2))
            self.assertEqual(len(received),1)

    def test_read_timeout_and_explicit_local_cancellation(self):
        from harness_core.execution import ModelCallFailure
        with model_server("stall") as (url,received,entered,*_):
            with self.assertRaisesRegex(ModelCallFailure,"read_timeout"):
                provider(url,read_timeout=.2,total_timeout=3).generate(request(),max_output_tokens=70)
            self.assertTrue(entered.is_set())
            self.assertEqual(len(received),1)
        with model_server("stall") as (url,received,entered,*_):
            cancel=Event()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(provider(url,read_timeout=6,total_timeout=8).generate_cancellable,
                                   request(),max_output_tokens=70,cancel=cancel)
                self.assertTrue(entered.wait(3))
                cancel.set()
                with self.assertRaisesRegex(ModelCallFailure,"cancelled"):
                    future.result(timeout=2)
            self.assertEqual(len(received),1)

    def test_redirect_non_success_and_bad_response_no_retry_or_raw_error(self):
        from harness_core.execution import ModelCallFailure
        for mode,reason in (("redirect","http_status"),("reject","http_status"),
                            ("malformed","invalid_response"),("duplicate","invalid_response"),
                            ("tool_calls","invalid_response"),("large","response_too_large")):
            with self.subTest(mode=mode),model_server(mode) as (url,received,*_):
                with self.assertRaisesRegex(ModelCallFailure,reason) as error:
                    provider(url,max_response_bytes=4096).generate(request(),max_output_tokens=70)
                self.assertEqual(len(received),1)
                self.assertNotIn("upstream-private",str(error.exception))
                if mode=="malformed":
                    self.assertEqual((error.exception.input_tokens,error.exception.output_tokens),(12,5))

    def test_endpoint_and_transport_bounds_are_host_only(self):
        for url in ("http://example.com/model","https://user:pass@example.com/model",
                    "https://example.com/model?token=secret","https://example.com/model#x",
                    "file:///etc/passwd","http://127.0.0.1.evil.example/model"):
            with self.subTest(url=url),self.assertRaises(ValueError):
                provider(url)
        with self.assertRaises(ValueError):
            provider("http://127.0.0.1:9999/model",allow_insecure_loopback=False)
        for kwargs in ({"total_timeout":0},{"read_timeout":True},{"max_response_bytes":1023},
                       {"model":"bad\nmodel"}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                provider("https://example.com/model",**kwargs)

    def test_unreported_usage_is_not_zero(self):
        with model_server("unknown_usage") as (url,*_):
            reply=provider(url).generate(request(),max_output_tokens=70)
            self.assertIsNone(reply.input_tokens)
            self.assertIsNone(reply.output_tokens)

    @unittest.skipUnless(shutil.which("openssl"),"requires openssl CLI for test certificate")
    def test_tls_requires_trusted_certificate_and_hostname(self):
        from harness_core.execution import ModelCallFailure
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cert,key=root/"cert.pem",root/"key.pem"
            subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                            "-subj","/CN=wrong.invalid","-addext","subjectAltName=IP:127.0.0.1",
                            "-keyout",str(key),"-out",str(cert)],check=True,timeout=15,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert,key)
            with model_server(tls=tls) as (url,received,*_):
                with self.assertRaisesRegex(ModelCallFailure,"connection_failed"):
                    provider(url).generate(request(),max_output_tokens=70)
                self.assertEqual(received,[])
                with patch.dict(os.environ,{"SSL_CERT_FILE":str(cert)}):
                    with self.assertRaisesRegex(ModelCallFailure,"connection_failed"):
                        provider(url.replace("127.0.0.1","localhost")).generate(request(),max_output_tokens=70)
                    reply=provider(url).generate(request(),max_output_tokens=70)
                self.assertEqual(reply.action["kind"],"plan")
                self.assertEqual(len(received),1)

    def test_real_http_factory_serves_both_independent_plugins(self):
        from harness_service.http_model import http_structured_adapter
        from harness_service.demo import open_demo,issue_demo_identities,ROUTE
        from examples.general_harness import fixture
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp,model_server() as (url,received,*_):
            plane,q,_=open_demo(Path(tmp)/"fixtures.sqlite")
            tokens=issue_demo_identities(plane)
            cfg=Path(tmp)/"routes.json"
            cfg.write_text(json.dumps({"version":1,"routes":{ROUTE:{"endpoint":url,"model":"fixture-v1",
                "allow_insecure_loopback":True,"total_timeout":3}}}),encoding="utf-8")
            catalog=AdapterCatalog()
            catalog.register(ROUTE,"structured",http_structured_adapter)
            with patch.dict(os.environ,{"HARNESS_HTTP_MODEL_CONFIG":str(cfg)}):
                worker=Worker(q,tokens["worker"],catalog)
                for name,approve in (("support",True),("quant",False)):
                    plugin,skill,tool,_,context=fixture(name)
                    tid=q.submit(tokens["requester"],name,dict(profile="leased",plugin_id=plugin.plugin_id,
                        version=plugin.version,skill=skill,allowed_tools=[tool],goal="Fixture",context=context,max_calls=1))["id"]
                    self.assertTrue(worker.run_once())
                    p=q.pending(tokens["reviewer"],tid)
                    q.review(tokens["reviewer"],tid,p["call_id"],p["binding"],approve)
                    self.assertTrue(worker.run_once())
                    done=q.get(tokens["requester"],tid)
                    self.assertEqual((done["status"],done["calls_used"]),("succeeded",int(approve)))
            self.assertEqual(len(received),6)

    def test_manifest_factory_uses_local_config_only(self):
        from harness_service.http_model import http_structured_adapter
        from harness_core.execution import RunPolicy
        from unittest.mock import patch
        # Factory rejects an unknown route and does not let model input choose a URL.
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Path(tmp)/"routes.json"
            cfg.write_text(json.dumps({"version":1,"routes":{"lease-test":{
                "endpoint":"https://example.com/model","model":"fixture-v1"}}}),encoding="utf-8")
            with patch.dict(os.environ,{"HARNESS_HTTP_MODEL_CONFIG":str(cfg)}):
                with self.assertRaises(ValueError):
                    http_structured_adapter(None,RunPolicy(route="unknown",adapter="structured"),"task")


class ManagedHTTPContracts:
    setUp=LeaseContracts.setUp
    task=LeaseContracts.task
    expire=LeaseContracts.expire

    def catalog(self,model):
        c=AdapterCatalog()
        c.register("lease-test","structured",lambda s,p,t:StructuredAgent(s,p,model))
        return c

    def test_approval_and_accounting_via_real_http(self):
        with model_server() as (url,received,*_):
            tid=self.task()["id"]
            runner=Worker(self.queue,self.tokens["worker"],self.catalog(provider(url)))
            self.assertTrue(runner.run_once())
            self.assertEqual(len(received),2)
            p=self.queue.pending(self.tokens["reviewer"],tid)
            self.queue.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],True)
            self.assertTrue(runner.run_once())
            result=self.queue.get(self.tokens["requester"],tid)
            self.assertEqual((result["status"],result["calls_used"]),("succeeded",1))
            trace=self.queue.execution(self.tokens["requester"],tid)
            self.assertEqual((trace["usage"]["model_calls"],trace["usage"]["reported_input_tokens"],
                              trace["usage"]["reported_output_tokens"]),(3,36,15))
            self.assertEqual(len(received),3)

    def test_timeout_settlement_and_breaker_no_implicit_replay(self):
        with model_server("stall") as (url,received,*_):
            self.plane.configure_route_guard("alpha","lease-test",failure_threshold=1)
            tid=self.task()["id"]
            runner=Worker(self.queue,self.tokens["worker"],self.catalog(provider(url,read_timeout=3,total_timeout=.45)))
            self.assertTrue(runner.run_once())
            self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"blocked")
            snap=self.queue.execution(self.tokens["requester"],tid)
            self.assertEqual(len(snap["trace"]),1)
            self.assertEqual(snap["trace"][0]["status"],"failed")
            self.assertIsNone(snap["trace"][0]["reported_input"])
            other=self.task("other")["id"]
            self.assertTrue(runner.run_once())
            self.assertEqual(len(received),1)
            self.assertEqual(self.queue.execution(self.tokens["requester"],other)["usage"]["model_calls"],0)

    def test_bad_action_preserves_provider_reported_usage(self):
        with model_server("malformed") as (url,*_):
            tid=self.task()["id"]
            Worker(self.queue,self.tokens["worker"],self.catalog(provider(url))).run_once()
            snap=self.queue.execution(self.tokens["requester"],tid)
            self.assertEqual(snap["trace"][0]["status"],"failed")
            self.assertEqual((snap["usage"]["reported_input_tokens"],snap["usage"]["reported_output_tokens"]),(12,5))
            self.assertEqual(snap["usage"]["unreported_calls"],0)

    def test_lost_fence_cancels_local_transport_and_keeps_unknown_reservation(self):
        with model_server("stall") as (url,received,entered,*_):
            tid=self.task()["id"]
            model=provider(url,read_timeout=7,total_timeout=9)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(Worker(self.queue,self.tokens["worker"],self.catalog(model)).run_once)
                self.assertTrue(entered.wait(5))
                self.expire(tid)
                self.assertTrue(future.result(timeout=5))
            self.assertEqual(len(received),1)
            snap=self.queue.execution(self.tokens["requester"],tid)
            self.assertEqual(snap["trace"][0]["status"],"reserved")
            self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"claimed")
            claim=self.queue.claim(self.tokens["worker"])
            self.assertEqual((claim.task_id,claim.fence.generation),(tid,2))

    def test_model_context_rechecks_fence_and_returns_only_pinned_snapshot(self):
        tid=self.task()["id"]
        claim=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],claim)
        runtime.claim(tid,"created",execution_policy=self.policy)
        ledger=ExecutionLedger(runtime)
        task,state,plugin,summary=ledger.model_context(tid,self.policy)
        self.assertEqual((task.id,plugin.plugin_id,state["plan"]),(tid,"support",[]))
        self.assertNotIn("T-1",json.dumps(summary))
        self.expire(tid)
        with self.assertRaises(PermissionError):
            ledger.model_context(tid,self.policy)


class SQLiteManagedHTTPTest(ManagedHTTPContracts,unittest.TestCase):
    open_plane=SQLiteLeaseTest.open_plane


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires explicit test PostgreSQL DSN")
class PostgresManagedHTTPTest(ManagedHTTPContracts,unittest.TestCase):
    open_plane=PostgresLeaseTest.open_plane


del SQLiteLeaseTest,PostgresLeaseTest
