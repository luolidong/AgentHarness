"""Restore to an empty isolated deployment and resume exact approval bindings."""
import unittest


class RecoveryDrillTest(unittest.TestCase):
    def test_sqlite_backup_restore_resumes_both_plugins_with_preserved_accounting(self):
        from examples.recovery_drill import sqlite_drill
        result=sqlite_drill()
        self.assertEqual(result["backend"],"sqlite")
        self.assertEqual(result["restored_tasks"],2)
        self.assertEqual(result["model_attempts_before"],4)
        self.assertEqual(result["model_attempts_after"],6)
        self.assertEqual(result["approved_tools"],1)
        self.assertEqual(result["rejected_tools"],1)
        self.assertTrue(result["exact_bindings"])
        self.assertTrue(result["quota_preserved"])
        self.assertTrue(result["route_guard_preserved"])
