"""H1 contract: real tenant/session policy and SQLite, with two business plugins."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from harness_core import PluginRegistry, SQLiteTaskStore
from harness_plugins.quant import quant_plugin
from harness_plugins.support import support_plugin


class ControlPlaneTest(unittest.TestCase):
    def setUp(self):
        from harness_core.control import ControlPlane
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "control.sqlite"
        self.registry = PluginRegistry()
        self.registry.register(support_plugin())
        self.registry.register(quant_plugin())
        self.plane = ControlPlane(self.registry, self.path)
        self.tenant("alpha")
        self.tenant("beta")
        self.tokens = {}
        for tenant in ("alpha", "beta"):
            for role in ("requester", "worker", "reviewer", "auditor"):
                self.issue(tenant, role, role)
        self.issue("alpha", "other", "requester")
        self.issue("alpha", "otherworker", "worker")

    def tenant(self, tenant):
        self.plane.provision_tenant(tenant, max_calls=2, max_active_tasks=2)

    def issue(self, tenant, actor, role, grants=None):
        if grants is None:
            grants = {("support", "1.0.0"): ["support_counts", "support_lookup"],
                      ("quant", "1.0.0"): ["quant_metrics"]}
        token = self.plane.issue_principal(tenant, actor, role, grants=grants)
        self.tokens[tenant, actor] = token
        return token

    def session(self, actor, tenant="alpha"):
        return self.plane.session(self.tokens[tenant, actor])

    def create(self, actor="requester", tenant="alpha", **overrides):
        options = dict(plugin_id="support", version="1.0.0", goal="Inspect tickets",
                       context={"tickets": [{"id": "A-1", "category": "login", "status": "open"}]},
                       skill="triage", allowed_tools=["support_counts"], max_calls=1,
                       worker="worker", reviewer="reviewer")
        options.update(overrides)
        return self.session(actor, tenant).create_task(**options)

    def propose(self, task, args=None):
        w = self.session("worker")
        w.claim(task.id, "created")
        return w.prepare_call(task.id, "c1", "support_counts", args or {})

    def test_role_separation_bound_approval_and_durable_result(self):
        task = self.create()
        worker, reviewer = self.session("worker"), self.session("reviewer")
        request = self.propose(task, {"status": "open"})
        self.assertEqual(reviewer.pending_request(task.id, "c1"), request)
        with self.assertRaises(PermissionError):
            worker.record_decision(request, approve=True)
        with self.assertRaises(PermissionError):
            reviewer.record_decision(replace(request, arguments_json='{"status":"closed"}'), approve=True)
        with self.assertRaises(PermissionError):
            worker.execute(task.id, "c1", "support_counts", {"status": "open"})
        reviewer.record_decision(request, approve=True)
        with self.assertRaises(PermissionError):
            reviewer.execute(task.id, "c1", "support_counts", {"status": "open"})
        with self.assertRaises(PermissionError):
            worker.execute(task.id, "c1", "support_counts", {"status": "closed"})
        self.assertEqual(worker.execute(task.id, "c1", "support_counts", {"status": "open"})["total"], 1)
        self.assertEqual(worker.execute(task.id, "c1", "support_counts", {"status": "open"})["total"], 1)
        worker.finish(task.id, "succeeded", "Done")
        from harness_core.control import ControlPlane
        reopened = ControlPlane(self.registry, self.path).session(self.tokens["alpha", "requester"])
        self.assertEqual(reopened.get_task(task.id).calls_used, 1)
        self.assertEqual(reopened.get_result(task.id, "c1")["total"], 1)
        events = self.session("auditor").security_audit()
        self.assertTrue(any(e["actor"] == "reviewer" and e["action"] == "review" and e["outcome"] == "allowed" for e in events))
        self.assertTrue(any(e["action"] == "review" and e["outcome"] == "denied" for e in events))

    def test_isolation_same_tenant_assignment_and_cross_tenant(self):
        task = self.create()
        for s in (self.session("requester", "beta"), self.session("other"), self.session("otherworker")):
            self.assertEqual(s.list_tasks(), [])
            for action in (s.get_task, s.audit, lambda t: s.get_result(t, "c1"),
                           lambda t: s.claim(t, "created")):
                with self.assertRaises(PermissionError):
                    action(task.id)
        self.assertEqual(self.session("auditor", "beta").list_tasks(), [])
        self.assertEqual([t.id for t in self.session("auditor").list_tasks()], [task.id])
        with self.assertRaises(PermissionError):
            self.session("requester").security_audit()

    def test_grants_plugin_versions_and_budget_cap(self):
        self.issue("alpha", "limited", "requester", {("support", "1.0.0"): ["support_counts"]})
        with self.assertRaises(PermissionError):
            self.create("limited", allowed_tools=["support_lookup"])
        with self.assertRaises(PermissionError):
            self.create(max_calls=3)
        with self.assertRaises(PermissionError):
            self.create(worker="reviewer")
        task = self.create()
        other = self.create(plugin_id="quant", context={"kind": "prices", "payload": [100, 110]},
                            skill="research", allowed_tools=["quant_metrics"])
        with self.assertRaises(PermissionError):
            self.create()
        w, r = self.session("worker"), self.session("reviewer")
        w.claim(other.id, "created")
        pending = w.prepare_call(other.id, "q1", "quant_metrics", {})
        r.record_decision(pending, approve=True)
        self.assertAlmostEqual(w.execute(other.id, "q1", "quant_metrics", {})["total_return"], .1)
        w.finish(other.id, "succeeded")
        self.assertNotEqual(self.create().id, task.id)

    def test_revoked_approver_prevents_execution_and_revoked_token_cannot_read(self):
        task = self.create()
        request = self.propose(task)
        self.session("reviewer").record_decision(request, approve=True)
        self.plane.revoke_principal("alpha", "reviewer")
        with self.assertRaises(PermissionError):
            self.session("worker").execute(task.id, "c1", "support_counts", {})
        self.assertEqual(self.session("requester").get_task(task.id).calls_used, 0)
        with self.assertRaises(PermissionError):
            self.session("reviewer").get_task(task.id)
        self.plane.revoke_principal("alpha", "worker")
        with self.assertRaises(PermissionError):
            self.session("worker").get_task(task.id)

    def test_rejection_is_immutable_and_does_not_execute(self):
        task = self.create()
        req = self.propose(task)
        r, w = self.session("reviewer"), self.session("worker")
        r.record_decision(req, approve=False)
        with self.assertRaises(PermissionError):
            r.record_decision(req, approve=True)
        with self.assertRaises(PermissionError):
            w.execute(task.id, "c1", "support_counts", {})
        self.assertEqual(w.get_task(task.id).calls_used, 0)

    def test_managed_database_has_no_legacy_runtime_bypass_or_raw_tokens(self):
        self.create()
        with self.assertRaises(PermissionError):
            SQLiteTaskStore(self.path)
        token = self.tokens["alpha", "requester"]
        with self.assertRaises(PermissionError):
            self.plane.session("invalid").list_tasks()
        with sqlite3.connect(self.path) as db:
            self.assertNotIn(token, "\n".join(db.iterdump()))
        with self.assertRaises(ValueError):
            self.plane.issue_principal("alpha", "requester", "worker", grants={})
        ordinary = self.path.with_name("legacy.sqlite")
        SQLiteTaskStore(ordinary)
        from harness_core.control import ControlPlane
        with self.assertRaises(ValueError):
            ControlPlane(self.registry, ordinary)

    def test_expired_identity_is_denied(self):
        token = self.plane.issue_principal("alpha", "expired", "auditor", grants={}, ttl_seconds=1)
        # Test expiration deterministically by changing persisted expiration to the past.
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE control_principals SET expires_at=0 WHERE tenant='alpha' AND actor='expired'")
        with self.assertRaises(PermissionError):
            self.plane.session(token).list_tasks()

    def test_failure_is_durable_and_duplicate_call_does_not_consume_again(self):
        task = self.create()
        req = self.propose(task, {"status": "invalid"})
        self.session("reviewer").record_decision(req, approve=True)
        worker = self.session("worker")
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "tool execution failed"):
                worker.execute(task.id, "c1", "support_counts", {"status": "invalid"})
        self.assertEqual(worker.get_task(task.id).calls_used, 1)
        self.assertEqual(sum(e["event"] == "tool_failed" for e in worker.audit(task.id)), 1)

    def test_cancel_and_host_recovery_release_quota_after_worker_revocation(self):
        task = self.create()
        other = self.create()
        self.session("requester").cancel_task(other.id)
        self.assertEqual(self.session("requester").get_task(other.id).status, "cancelled")
        self.session("worker").claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.session("requester").cancel_task(task.id)
        self.plane.revoke_principal("alpha", "worker")
        with self.assertRaises(ValueError):
            self.plane.recover_task("alpha", task.id, confirmed_stopped=False)
        with self.assertRaises(PermissionError):
            self.plane.recover_task("beta", task.id, confirmed_stopped=True)
        self.plane.recover_task("alpha", task.id, confirmed_stopped=True)
        self.session("requester").cancel_task(task.id)
        self.assertEqual(self.session("requester").get_task(task.id).status, "cancelled")

    def test_concurrent_replay_and_decision_audit_binding(self):
        from concurrent.futures import ThreadPoolExecutor
        task = self.create()
        req = self.propose(task)
        self.session("reviewer").record_decision(req, approve=True)
        worker = self.session("worker")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: worker.execute(task.id, "c1", "support_counts", {}), range(2)))
        self.assertEqual([r["total"] for r in results], [1, 1])
        self.assertEqual(worker.get_task(task.id).calls_used, 1)
        audit = self.session("auditor").security_audit()
        self.assertTrue(any(e["actor"] == "reviewer" and e["action"] == "review_approved"
                            and e["binding"] == req.binding and e["task_id"] == task.id for e in audit))
        self.assertTrue(all(e["tenant"] == "alpha" for e in audit))

    def test_public_demo_cross_tenant_and_no_secret_output(self):
        import subprocess
        import sys
        raw = subprocess.check_output([sys.executable, "-m", "examples.control_plane_demo",
                                       "--plugin", "quant", "--decision", "approve"], text=True)
        report = json.loads(raw)
        self.assertEqual(report["tenant_boundary"], "denied")
        self.assertEqual(report["after"]["calls_used"], 1)
        self.assertAlmostEqual(report["result"]["total_return"], .1)
        self.assertNotIn("token", report)
