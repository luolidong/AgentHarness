import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_study import request
from quant_harness.harness.runtime import BACKTEST_TOOL, STUDY_TOOL, ResearchStore
from quant_harness.quant.study import EvaluationGate


class StudyRuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tasks.sqlite"
        self.store = ResearchStore(self.path)
        self.plan = request(gate=EvaluationGate("0.99", "0.01", "0.01", 20))

    def task(self, allowed=(STUDY_TOOL,)):
        return self.store.create_study_task("Test fixed hypotheses", self.plan, allowed_tools=allowed)

    def test_approval_and_idempotent_failed_gate_memory(self):
        task = self.task()
        self.assertEqual(task.study_request, self.plan)
        self.store.claim(task.id, "created")
        with self.assertRaises(PermissionError):
            self.store.run_study(task.id, "call")
        self.store.record_decision(task.id, "call", True)
        with self.assertRaises(PermissionError):
            self.store.run_backtest(task.id, "call")
        result = self.store.run_study(task.id, "call")
        self.assertFalse(result["evaluation"]["passed"])
        fresh = ResearchStore(self.path)
        self.assertEqual(fresh.run_study(task.id, "call"), result)
        self.assertEqual(fresh.get_task(task.id).calls_used, 1)
        self.assertEqual(fresh.get_result(task.id, "call"), result)
        fresh.finish(task.id, "succeeded", "evaluation did not pass")
        entry, = fresh.study_memory(dataset_hash=task.dataset_hash)
        self.assertEqual(entry["study_id"], self.plan.study_id)
        self.assertEqual(entry["outcome"], "succeeded")
        self.assertFalse(entry["summary"]["evaluation"]["passed"])
        self.assertNotIn("folds", entry["summary"])

    def test_denied_and_rejected_studies_not_executed(self):
        denied = self.task(())
        self.store.claim(denied.id, "created")
        with self.assertRaises(PermissionError):
            self.store.record_decision(denied.id, "call", True)
        with self.assertRaises(ValueError):
            self.task((BACKTEST_TOOL,))
        rejected = self.task()
        self.store.claim(rejected.id, "created")
        self.store.record_decision(rejected.id, "call", False)
        with self.assertRaises(PermissionError):
            self.store.run_study(rejected.id, "call")
        self.assertEqual(self.store.get_task(rejected.id).calls_used, 0)
        memory = self.store.study_memory(study_id=self.plan.study_id)
        self.assertEqual([m["outcome"] for m in memory], ["rejected"])
        self.assertIsNone(memory[0]["summary"])

    def test_tampered_plan_is_recorded_as_failure(self):
        task = self.task()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "call", True)
        changed = self.plan.payload()
        changed["gate"]["min_fills"] = 1
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE study_requests SET request=? WHERE task_id=?",
                       (json.dumps(changed), task.id))
        with self.assertRaises(ValueError):
            self.store.get_task(task.id)
        with self.assertRaises(RuntimeError):
            self.store.run_study(task.id, "call")
        entry, = self.store.study_memory()
        self.assertEqual(entry["outcome"], "failed")
        self.assertIsNone(entry["summary"])

    def test_memory_filters_and_limit(self):
        task = self.task()
        self.store.claim(task.id, "created")
        self.store.record_decision(task.id, "call", False)
        self.assertEqual(self.store.study_memory(dataset_hash="a" * 64), [])
        self.assertEqual(self.store.study_memory(study_id="b" * 64), [])
        self.assertEqual(len(self.store.study_memory(limit=1)), 1)
        with self.assertRaises(ValueError):
            self.store.study_memory(limit=101)

    def test_legacy_database_migrates_without_losing_metrics(self):
        task = self.store.create_task("Old task", [10, 12])
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE study_requests")
        fresh = ResearchStore(self.path)
        self.assertEqual(task, fresh.get_task(task.id))
