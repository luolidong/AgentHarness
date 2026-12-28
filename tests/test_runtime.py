import tempfile
import unittest
from pathlib import Path

from quant_harness.harness.runtime import ResearchStore
from quant_harness.harness.skills import Skill, SkillRegistry

TOOL = "research_price_metrics"


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "tasks.sqlite"
        self.store = ResearchStore(self.path)

    def create(self, *, allowed=(TOOL,), budget=2):
        return self.store.create_task("Describe prices", [100, 120, 90, 110],
                                      allowed_tools=allowed, max_calls=budget)

    def test_task_context_persisted_and_immutable(self):
        task = self.create()
        loaded = ResearchStore(self.path).get_task(task.id)
        self.assertEqual(loaded.prices, (100, 120, 90, 110))
        self.assertEqual(loaded.dataset_hash, task.dataset_hash)
        self.assertEqual(len(loaded.dataset_hash), 64)
        self.assertEqual(loaded.skill.version, "1.0.0")
        self.assertEqual(loaded.status, "created")

    def test_invalid_task_rejected(self):
        for budget in [-1, True, 101]:
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                self.create(budget=budget)
        with self.assertRaises(ValueError):
            self.create(allowed=("place_order",))
        with self.assertRaises(ValueError):
            self.store.create_task("bad", [0, 1])

    def test_default_deny_and_unapproved_calls_do_not_consume_budget(self):
        task = self.store.create_task("Research", [1, 2])
        self.store.claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "call-1")
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)
        task = self.create()
        self.store.claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "call-1")
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)

    def test_approval_bound_to_task_and_call_and_replay_is_free(self):
        task = self.create(budget=1)
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "approved-call", True)
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "different-call")
        first = self.store.run_metrics(task.id, "approved-call")
        self.assertAlmostEqual(first["total_return"], 0.1)
        self.assertEqual(first["max_drawdown"], 0.25)
        reopened = ResearchStore(self.path)
        self.assertEqual(reopened.run_metrics(task.id, "approved-call"), first)
        self.assertEqual(reopened.get_result(task.id, "approved-call"), first)
        with self.assertRaises(KeyError):
            reopened.get_result(task.id, "different-call")
        self.assertEqual(reopened.get_task(task.id).calls_used, 1)
        with self.assertRaises(PermissionError):
            reopened.record_decision(task.id, "over-budget", True)
        self.assertEqual(reopened.get_task(task.id).calls_used, 1)
        second = self.create()
        self.store.claim(second.id, "created")
        with self.assertRaises(PermissionError):
            reopened.run_metrics(second.id, "approved-call")

    def test_rejection_and_conflicting_decision(self):
        task = self.create()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "rejected", False)
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "rejected")
        with self.assertRaises(PermissionError):
            self.store.record_decision(task.id, "rejected", True)
        self.assertEqual(self.store.get_task(task.id).calls_used, 0)

    def test_claim_is_compare_and_set_and_recovery_explicit(self):
        task = self.create()
        self.store.claim(task.id, "created")
        with self.assertRaises(RuntimeError):
            ResearchStore(self.path).claim(task.id, "created")
        with self.assertRaises(RuntimeError):
            self.store.recover_abandoned(task.id, confirmed_stopped=False)
        self.store.recover_abandoned(task.id, confirmed_stopped=True)
        self.assertEqual(self.store.get_task(task.id).status, "failed")
        self.store.claim(task.id, "failed")
        self.store.finish(task.id, "succeeded")
        with self.assertRaises(RuntimeError):
            self.store.claim(task.id, "failed")
        with self.assertRaises(PermissionError):
            self.store.run_metrics(task.id, "call")

    def test_audit_survives_restart_without_prices(self):
        task = self.create()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "call", True)
        self.store.run_metrics(task.id, "call")
        self.store.finish(task.id, "succeeded")
        audit = ResearchStore(self.path).audit(task.id)
        self.assertEqual([e["event"] for e in audit],
                         ["created", "claimed", "approved", "tool_succeeded", "succeeded"])
        self.assertEqual([e["sequence"] for e in audit], sorted(e["sequence"] for e in audit))
        self.assertTrue(all("prices" not in e for e in audit))


class SkillTest(unittest.TestCase):
    def test_duplicate_and_unknown_skills(self):
        registry = SkillRegistry()
        skill = Skill("example", "1.0.0", "Analyze returns")
        registry.register(skill)
        self.assertEqual(registry.get("example"), skill)
        with self.assertRaises(ValueError):
            registry.register(Skill("example", "2.0.0", "replacement"))
        with self.assertRaises(KeyError):
            registry.get("missing")

    def test_skill_name_cannot_escape_virtual_directory(self):
        with self.assertRaises(ValueError):
            Skill("../escape", "1.0", "malicious path")

    def test_skill_snapshot_survives_registry_update(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = SkillRegistry()
            registry.register(Skill("custom-price", "1.0", "First version"))
            store = ResearchStore(Path(directory) / "state.sqlite", skills=registry)
            task = store.create_task("Research", [1, 2], skill_name="custom-price")
            replacement = SkillRegistry()
            replacement.register(Skill("custom-price", "2.0", "New version"))
            restored = ResearchStore(Path(directory) / "state.sqlite", skills=replacement)
            self.assertEqual(restored.get_task(task.id).skill.instructions, "First version")
            self.assertEqual(restored.get_task(task.id).skill.version, "1.0")
