"""Contract tests: the core knows nothing about the business."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from harness_core import Field, ToolSpec, SkillSpec, PluginSpec, PluginRegistry, HarnessRuntime, SQLiteTaskStore


def demo_plugin(version="1.0.0", *, description="Count records"):
    def validate(context):
        if set(context) != {"items"} or not isinstance(context["items"], list):
            raise ValueError("items required")
        return context
    def count(context, args):
        return {"count": len([x for x in context["items"] if x == args["label"]])}
    def total(context, args):
        return {"total": len(context["items"])}
    def fail(context, args):
        raise ValueError("private handler failure")
    return PluginSpec("records", version, description,
        tools=(
            ToolSpec("records_count", "Count fixed records by label", count,
                     fields=(Field("label", "string"),)),
            ToolSpec("records_total", "Count all fixed records", total),
            ToolSpec("records_fail", "Fail deliberately", fail),
        ), skills=(SkillSpec("analyze", "1.0.0", "Describe the results accurately."),),
        validate_context=validate, summarize_context=lambda ctx: {"record_count": len(ctx["items"])})


class CoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "harness.sqlite"
        self.registry = PluginRegistry()
        self.registry.register(demo_plugin())
        self.runtime = HarnessRuntime(self.registry, SQLiteTaskStore(self.path))

    def task(self, **kw):
        options = dict(plugin_id="records", version="1.0.0", goal="Assess records",
                       context={"items": ["a", "b", "a"]}, skill="analyze",
                       allowed_tools=["records_count", "records_total"], max_calls=2)
        options.update(kw)
        return self.runtime.create_task(**options)

    def approve(self, task, call_id, name, args):
        approval = self.runtime.prepare_call(task.id, call_id, name, args)
        self.runtime.record_decision(approval, approve=True)
        return approval

    def test_multiple_tools_exact_binding_and_durable_replay(self):
        task = self.task()
        self.runtime.claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.runtime.execute(task.id, "one", "records_count", {"label": "a"})
        approval = self.approve(task, "one", "records_count", {"label": "a"})
        with self.assertRaises(PermissionError):
            self.runtime.execute(task.id, "one", "records_count", {"label": "b"})
        with self.assertRaises(PermissionError):
            self.runtime.execute(task.id, "one", "records_total", {})
        self.assertEqual(self.runtime.execute(task.id, "one", "records_count", {"label": "a"}), {"count": 2})
        reopened = HarnessRuntime(self.registry, SQLiteTaskStore(self.path))
        self.assertEqual(reopened.execute(task.id, "one", "records_count", {"label": "a"}), {"count": 2})
        self.assertEqual(reopened.get_task(task.id).calls_used, 1)
        self.approve(task, "two", "records_total", {})
        self.assertEqual(reopened.execute(task.id, "two", "records_total", {}), {"total": 3})
        with self.assertRaises(PermissionError):
            self.approve(task, "three", "records_total", {})
        self.assertEqual(reopened.get_result(task.id, "two"), {"total": 3})
        self.assertEqual(reopened.get_task(task.id).calls_used, 2)
        self.assertEqual(approval.arguments, {"label": "a"})

    def test_default_deny_schema_and_rejection(self):
        denied = self.task(allowed_tools=[])
        self.runtime.claim(denied.id, "created")
        with self.assertRaises(PermissionError):
            self.runtime.prepare_call(denied.id, "a", "records_total", {})
        with self.assertRaises(ValueError):
            self.task(allowed_tools=["not_registered"])
        task = self.task()
        self.runtime.claim(task.id, "created")
        for args in ({}, {"label": 3}, {"label": "a", "path": "/secret"}):
            with self.assertRaises(ValueError):
                self.runtime.prepare_call(task.id, "bad", "records_count", args)
        approval = self.runtime.prepare_call(task.id, "reject", "records_total", {})
        self.runtime.record_decision(approval, approve=False)
        with self.assertRaises(PermissionError):
            self.runtime.execute(task.id, "reject", "records_total", {})
        with self.assertRaises(PermissionError):
            self.runtime.record_decision(approval, approve=True)
        self.assertEqual(self.runtime.get_task(task.id).calls_used, 0)
        self.assertIn("rejected", [e["event"] for e in self.runtime.audit(task.id)])

    def test_scope_and_version_pin(self):
        task = self.task()
        self.runtime.claim(task.id, "created")
        self.approve(task, "a", "records_total", {})
        other = self.task()
        self.runtime.claim(other.id, "created")
        with self.assertRaises(PermissionError):
            self.runtime.execute(other.id, "a", "records_total", {})
        self.registry.register(demo_plugin("2.0.0"))
        self.assertEqual(self.runtime.execute(task.id, "a", "records_total", {}), {"total": 3})
        changed = PluginRegistry()
        changed.register(demo_plugin(description="Modified manifest"))
        rebound = HarnessRuntime(changed, SQLiteTaskStore(self.path))
        with self.assertRaises(PermissionError):
            rebound.execute(task.id, "a", "records_total", {})
        missing = HarnessRuntime(PluginRegistry(), SQLiteTaskStore(self.path))
        with self.assertRaises(PermissionError):
            missing.execute(task.id, "a", "records_total", {})

    def test_frozen_context_and_failed_call_consumes_once(self):
        source = {"items": ["a"]}
        task = self.task(context=source, allowed_tools=["records_fail", "records_total"])
        source["items"].append("b")
        task.context["items"].append("c")
        self.runtime.claim(task.id, "created")
        self.approve(task, "failed", "records_fail", {})
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "tool execution failed"):
                self.runtime.execute(task.id, "failed", "records_fail", {})
        self.assertEqual(self.runtime.get_task(task.id).calls_used, 1)
        self.approve(task, "ok", "records_total", {})
        self.assertEqual(self.runtime.execute(task.id, "ok", "records_total", {}), {"total": 1})
        self.runtime.finish(task.id, "succeeded", "Done")
        self.assertEqual(self.runtime.list_tasks(plugin_id="records")[0].status, "succeeded")
        self.assertNotIn("private handler", json.dumps(self.runtime.audit(task.id)))

    def test_context_integrity_and_registry_duplicate(self):
        task = self.task()
        with self.assertRaises(ValueError):
            self.registry.register(demo_plugin())
        with sqlite3.connect(self.path) as db:
            spec = json.loads(task.spec_json)
            spec["context"]["items"].append("tampered")
            db.execute("UPDATE harness_tasks SET spec=? WHERE id=?", (json.dumps(spec), task.id))
        with self.assertRaises(ValueError):
            self.runtime.get_task(task.id)

    def test_new_core_imports_without_quant_or_llm(self):
        import subprocess, sys
        script = """import sys
import harness_core
assert not any(x.startswith(('quant_harness','deepagents','langchain')) for x in sys.modules)
"""
        subprocess.run([sys.executable, "-c", script], check=True)

    def test_plugin_namespaces_and_materialized_tool_grants(self):
        from dataclasses import replace
        with self.assertRaises(ValueError):
            replace(demo_plugin(), tools=(ToolSpec("task", "Reserved", lambda c, a: {}),))
        with self.assertRaises(ValueError):
            replace(demo_plugin(), tools=(ToolSpec("support_lookup", "Other namespace", lambda c, a: {}),))
        with self.assertRaises(ValueError):
            ToolSpec("records_write", "Write", lambda c, a: {}, effect="write")
        task = self.task(allowed_tools=iter(["records_total"]))
        self.assertEqual(task.allowed_tools, ("records_total",))
