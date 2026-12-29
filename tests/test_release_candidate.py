"""RC release gates and fail-closed restored action recovery."""
import os
import unittest
from test_actions import SQLiteActionTest, PostgresActionTest, ActionContracts


class QuarantineContracts(ActionContracts):
    # Inherit fixtures only, not the entire previous suite (below classes bind
    # individual methods instead of inheriting this mixin).
    def test_restored_actions_quarantine(self):
        self.setup_actions()
        pending=self.submit("pending")
        ready=self.submit("ready");self.approve(ready)
        dispatched=self.submit("dispatched");self.approve(dispatched)
        # Select an actual ready item (ordering may differ by timestamp).
        claim=self.actions.claim(self.t["worker"])
        self.assertIsNotNone(claim)
        self.adapter.execute(claim.id,claim.tenant,claim.arguments,parent=claim.parent)
        with self.assertRaises(ValueError):
            self.plane.quarantine_restored_actions(confirmed_stopped=False,confirmed_restored=True)
        with self.assertRaises(ValueError):
            self.plane.quarantine_restored_actions(confirmed_stopped=True,confirmed_restored=False)
        report=self.plane.quarantine_restored_actions(confirmed_stopped=True,confirmed_restored=True)
        self.assertEqual(report["policies_disabled"],2)
        self.assertEqual(report["actions_quarantined"],3)
        for view in (pending,ready,dispatched):
            self.assertEqual(self.actions.get(self.t["requester"],view["id"])["state"],"uncertain")
        self.assertIsNone(self.actions.claim(self.t["worker"]))
        with self.assertRaises(PermissionError):
            self.actions.settle(self.t["worker"],claim,{"receipt":"late"})
        self.assertEqual(self.actions.reconcile("alpha",claim.id,confirmed_stopped=True)["state"],"succeeded")
        self.assertEqual(self.actions.reconcile("alpha",pending["id"],confirmed_stopped=True)["state"],"uncertain")
        self.assertEqual(self.adapter.calls,1)
        with self.assertRaises(PermissionError):
            self.submit("new")
        self.actions.set_enabled("alpha",self.spec_action.key,True)
        self.assertIsNone(self.actions.claim(self.t["worker"])) # never requeue old action
        self.assertEqual(self.plane.quarantine_restored_actions(confirmed_stopped=True,confirmed_restored=True)["actions_quarantined"],0)

class SQLiteQuarantineTest(unittest.TestCase):
    setUp=ActionContracts.setUp
    setup_actions=ActionContracts.setup_actions
    submit=ActionContracts.submit
    approve=ActionContracts.approve
    open_plane=SQLiteActionTest.open_plane
    test_restored_actions_quarantine=QuarantineContracts.test_restored_actions_quarantine

@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL")
class PostgresQuarantineTest(unittest.TestCase):
    setUp=ActionContracts.setUp
    setup_actions=ActionContracts.setup_actions
    submit=ActionContracts.submit
    approve=ActionContracts.approve
    open_plane=PostgresActionTest.open_plane
    test_restored_actions_quarantine=QuarantineContracts.test_restored_actions_quarantine

del SQLiteActionTest,PostgresActionTest

class ReleaseChecks(unittest.TestCase):
    def test_gate_unittest_summary_fails_closed(self):
        from scripts.release_gate import test_result
        self.assertEqual(test_result("Ran 17 tests in 0.4s\n\nOK\n",0,require_no_skips=True),
                         {"tests":17,"skipped":0,"passed":True})
        self.assertFalse(test_result("Ran 17 tests in 0.4s\n\nOK (skipped=2)\n",0,require_no_skips=True)["passed"])
        self.assertFalse(test_result("Ran 17 tests in 0.4s\n\nFAILED (failures=1)\n",1,require_no_skips=False)["passed"])
        self.assertFalse(test_result("nothing ran",0,require_no_skips=False)["passed"])
        self.assertFalse(test_result("Ran 0 tests in 0.4s\n\nOK\n",0,require_no_skips=False)["passed"])

    def test_actual_restore_of_pre_dispatch_snapshot_is_quarantined(self):
        from examples.recovery_drill import action_restore_drill
        report=action_restore_drill()
        self.assertEqual(report["external_effects"],1)
        self.assertEqual(report["recovered_actions"],1)
        self.assertEqual(report["blocked_replays"],1)
        self.assertEqual(report["remaining_uncertain"],1)
