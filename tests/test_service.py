"""H3 durable service/queue: real threads and processes use the H1/H2 database."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest

from harness_core import ControlPlane, PluginRegistry
from harness_core.execution import RunPolicy, ModelReply
from harness_plugins.quant import quant_plugin
from harness_plugins.support import support_plugin


class Provider:
    route = "offline"
    def generate(self, request, *, max_output_tokens):
        if not request["plan"]:
            return ModelReply({"kind":"plan","steps":["Run authorized tool"]})
        if request["plan"][0]["status"] == "pending":
            return ModelReply({"kind":"tool","step":1,"tool":request["tools"][0]["name"],"arguments":{}})
        return ModelReply({"kind":"final","answer":"Reviewed analysis complete."})


class ServiceTest(unittest.TestCase):
    def setUp(self):
        from harness_service.queue import ServiceProfile, SQLiteTaskQueue
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "control.sqlite"
        self.registry = PluginRegistry()
        self.registry.register(support_plugin())
        self.registry.register(quant_plugin())
        self.plane = ControlPlane(self.registry, self.db)
        self.policy = RunPolicy(route="offline",adapter="structured")
        self.profile = ServiceProfile("demo", self.policy, "worker", "reviewer", ("alpha","beta"))
        self.queue = SQLiteTaskQueue(self.plane, [self.profile])
        self.tokens = {}
        for tenant in ("alpha","beta"):
            self.plane.provision_tenant(tenant)
            for role in ("requester","worker","reviewer","auditor"):
                self.tokens[tenant,role] = self.plane.issue_principal(tenant,role,role, grants={
                    ("support","1.0.0"):["support_counts"],("quant","1.0.0"):["quant_metrics"]})
    def token(self, role, tenant="alpha"):
        return self.tokens[tenant,role]

    def spec(self, plugin="support"):
        if plugin=="support":
            tool,skill,context = "support_counts","triage",{"tickets":[{"id":"T-1","category":"login","status":"open"}]}
        else:
            tool,skill,context = "quant_metrics","research",{"kind":"prices","payload":[100,110]}
        return {"profile":"demo","plugin_id":plugin,"version":"1.0.0","skill":skill,
                "allowed_tools":[tool],"goal":"Analyze fixture","context":context,"max_calls":1}

    def submit(self, key="key-1", plugin="support", tenant="alpha"):
        return self.queue.submit(self.token("requester",tenant),key,self.spec(plugin))

    def worker(self, tenant="alpha"):
        from harness_service.worker import Worker, AdapterCatalog
        from harness_core.adapters.structured import StructuredAgent
        from harness_service.queue import SQLiteTaskQueue
        catalog = AdapterCatalog()
        catalog.register("offline","structured", lambda session, policy, task_id: StructuredAgent(session,policy,Provider()))
        reopened = SQLiteTaskQueue(ControlPlane(self.registry,self.db),[self.profile])
        return Worker(reopened,self.token("worker",tenant),catalog)

    def test_atomic_idempotent_submit_and_cross_tenant_visibility(self):
        a = self.submit()
        self.assertEqual(self.submit()["id"],a["id"])
        with self.assertRaises(ValueError):
            self.submit(plugin="quant")
        other = self.submit(tenant="beta")
        self.assertNotEqual(a["id"],other["id"])
        with self.assertRaises(PermissionError):
            self.queue.get(self.token("requester","beta"),a["id"])
        with self.assertRaises(PermissionError):
            self.queue.submit(self.token("worker"),"bad",self.spec())
        self.assertEqual(self.queue.list(self.token("requester"))[0]["id"],a["id"])

    def test_queue_runs_two_plugins_with_independent_review_after_restart(self):
        for plugin,approve in (("support",True),("quant",True),("support",False)):
            task = self.submit(key=plugin+str(approve),plugin=plugin)
            self.assertTrue(self.worker().run_once())
            waiting = self.queue.get(self.token("requester"),task["id"])
            self.assertEqual(waiting["queue"],"parked")
            self.assertEqual(waiting["status"],"waiting_approval")
            pending = self.queue.pending(self.token("reviewer"),task["id"])
            with self.assertRaises(PermissionError):
                self.queue.review(self.token("requester"),task["id"],pending["call_id"],pending["binding"],approve)
            with self.assertRaises(PermissionError):
                self.queue.review(self.token("reviewer"),task["id"],pending["call_id"],"forged",approve)
            self.queue.review(self.token("reviewer"),task["id"],pending["call_id"],pending["binding"],approve)
            self.assertTrue(self.worker().run_once())
            done = self.queue.get(self.token("requester"),task["id"])
            self.assertEqual((done["queue"],done["status"],done["calls_used"]),("done","succeeded",int(approve)))
            if approve:
                result = self.queue.result(self.token("requester"),task["id"],pending["call_id"])
                self.assertAlmostEqual(result["total" if plugin=="support" else "total_return"],1 if plugin=="support" else .1)
        self.assertEqual(self.queue.metrics(self.token("auditor"))["done"],3)

    def test_atomic_claim_and_confirmed_recovery(self):
        task = self.submit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(pool.map(lambda _:self.queue.claim(self.token("worker")),range(2)))
        leases = [l for l in leases if l is not None]
        self.assertEqual(len(leases),1)
        self.assertIsNone(self.queue.claim(self.token("worker","beta")))
        with self.assertRaises(PermissionError):
            self.queue.cancel(self.token("requester"),task["id"])
        with self.assertRaises(ValueError):
            self.queue.recover_claim("alpha",task["id"],confirmed_stopped=False)
        self.queue.recover_claim("alpha",task["id"],confirmed_stopped=True)
        with self.assertRaises(PermissionError):
            self.queue.settle(self.token("worker"),leases[0])
        self.assertTrue(self.worker().run_once())
        self.assertEqual(self.queue.get(self.token("requester"),task["id"])["queue"],"parked")

    def test_running_recovery_is_blocked_until_retry_and_preserves_budget(self):
        from harness_core.execution import ExecutionLedger
        task = self.submit()
        lease = self.queue.claim(self.token("worker"))
        session = self.plane.session(self.token("worker"))
        session.claim(task["id"],"created",execution_policy=self.policy)
        ledger = ExecutionLedger(session)
        ledger.reserve(task["id"],self.policy,{"test":"abandoned model request"})
        self.queue.recover_claim("alpha",task["id"],confirmed_stopped=True)
        self.assertEqual(self.queue.get(self.token("requester"),task["id"])["status"],"failed")
        self.assertEqual(self.queue.get(self.token("requester"),task["id"])["queue"],"blocked")
        self.assertIsNone(self.queue.claim(self.token("worker")))
        self.queue.retry(self.token("requester"),task["id"])
        self.assertTrue(self.worker().run_once())
        self.assertEqual(ledger.snapshot(task["id"])["usage"]["model_calls"],3)

    def test_cancel_queued_and_revoked_review(self):
        task = self.submit()
        self.queue.cancel(self.token("requester"),task["id"])
        self.assertIsNone(self.queue.claim(self.token("worker")))
        self.assertEqual(self.queue.get(self.token("requester"),task["id"])["status"],"cancelled")
        task2 = self.submit(key="key-2")
        self.worker().run_once()
        p = self.queue.pending(self.token("reviewer"),task2["id"])
        self.queue.review(self.token("reviewer"),task2["id"],p["call_id"],p["binding"],True)
        self.plane.revoke_principal("alpha","reviewer")
        self.assertIsNone(self.queue.claim(self.token("worker")))
        self.assertEqual(self.queue.get(self.token("requester"),task2["id"])["calls_used"],0)

    def test_http_auth_and_strict_json_contract(self):
        from harness_service.http import make_server
        import http.client
        import threading
        server = make_server(self.queue,"127.0.0.1",0)
        th = threading.Thread(target=server.serve_forever,daemon=True)
        th.start()
        self.addCleanup(th.join,2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def req(method,path,body=None,token=None,raw=None,key=None):
            c = http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            headers={}
            if token: headers["Authorization"]="Bearer "+token
            if body is not None or raw is not None: headers["Content-Type"]="application/json"
            if key: headers["Idempotency-Key"]=key
            c.request(method,path,body=raw if raw is not None else json.dumps(body) if body is not None else None,headers=headers)
            r=c.getresponse()
            data=json.loads(r.read())
            c.close()
            return r.status,data
        self.assertEqual(req("GET","/healthz")[0],200)
        self.assertEqual(req("GET","/v1/tasks")[0],401)
        self.assertEqual(req("GET","/v1/tasks",token="bad")[0],403)
        self.assertEqual(req("POST","/v1/tasks",raw='{"profile":"demo","profile":"other"}',
                             token=self.token("requester"),key="bad")[0],400)
        status,task=req("POST","/v1/tasks",self.spec(),self.token("requester"),key="http-1")
        self.assertEqual(status,202)
        self.assertEqual(req("GET","/v1/tasks/"+task["id"],token=self.token("requester","beta"))[0],403)
        self.assertEqual(req("GET","/v1/tasks/"+task["id"],token=self.token("requester"))[0],200)
        self.worker().run_once()
        path="/v1/tasks/"+task["id"]+"/pending"
        status,p=req("GET",path,token=self.token("reviewer"))
        self.assertEqual(status,200)
        status,_=req("POST","/v1/tasks/"+task["id"]+"/review",
                     {"call_id":p["call_id"],"binding":p["binding"],"approve":True},self.token("reviewer"))
        self.assertEqual(status,202)
        self.worker().run_once()
        status,done=req("GET","/v1/tasks/"+task["id"],token=self.token("requester"))
        self.assertEqual((status,done["status"]),(200,"succeeded"))

    def test_host_config_replaces_plugins_and_profiles_without_service_changes(self):
        from harness_service.config import load_deployment
        document={
            "version":1,
            "plugins":["harness_plugins.support:support_plugin"],
            "routes":[{"route":"offline-demo-v1","adapter":"structured",
                       "factory":"harness_service.offline:offline_adapter"}],
            "profiles":[{"name":"tickets","policy":{"route":"offline-demo-v1","adapter":"structured"},
                         "worker":"executor","reviewer":"approver","tenants":["other-org"]}],
            "tenants":[{"tenant":"other-org","max_calls":1,"max_active_tasks":2}],
            "principals":[{"tenant":"other-org","actor":actor,"role":role,
                           "grants":[{"plugin_id":"support","version":"1.0.0","tools":["support_counts"]}]}
                for actor,role in [("author","requester"),("executor","worker"),("approver","reviewer")]]
        }
        file=self.db.with_name("deployment.json")
        file.write_text(json.dumps(document))
        deployment=load_deployment(file)
        plane,queue,catalog=deployment.open(self.db.with_name("replacement.sqlite"))
        tokens=deployment.provision(plane)
        self.assertEqual([p[0] for p in deployment.registry.inventory()],["support"])
        task=queue.submit(tokens["other-org.author"],"custom-key",{**self.spec(),"profile":"tickets"})
        from harness_service.worker import Worker
        self.assertTrue(Worker(queue,tokens["other-org.executor"],catalog).run_once())
        pending=queue.pending(tokens["other-org.approver"],task["id"])
        queue.review(tokens["other-org.approver"],task["id"],pending["call_id"],pending["binding"],True)
        self.assertTrue(Worker(queue,tokens["other-org.executor"],catalog).run_once())
        self.assertEqual(queue.get(tokens["other-org.author"],task["id"])["status"],"succeeded")
