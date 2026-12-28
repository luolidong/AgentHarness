import unittest

from quant_harness.harness.tools import ToolRegistry, ToolSession
from quant_harness.quant.metrics import summarize_prices


class ToolSessionTest(unittest.TestCase):
    def setUp(self):
        self.registry = ToolRegistry()
        self.registry.register("summarize_prices", summarize_prices)

    def session(self, allowed=frozenset({"summarize_prices"}), budget=2):
        return ToolSession(self.registry, task_id="test-run",
                           allowed_tools=allowed, max_calls=budget)

    def test_allowed_tool_and_audit(self):
        session = self.session()
        result = session.call("summarize_prices", prices=[100, 120, 90])
        self.assertAlmostEqual(result.total_return, -0.1)
        event, = session.audit
        self.assertEqual(event.task_id, "test-run")
        self.assertEqual(event.tool, "summarize_prices")
        self.assertEqual(event.status, "succeeded")
        self.assertEqual(session.calls_used, 1)

    def test_default_deny(self):
        session = ToolSession(self.registry, task_id="deny", max_calls=1)
        with self.assertRaises(PermissionError):
            session.call("summarize_prices", prices=[100, 90])
        self.assertEqual(session.calls_used, 0)
        self.assertEqual(session.audit[0].status, "denied")

    def test_unknown_tool_even_if_allowlisted_is_denied(self):
        session = self.session(allowed={"missing"})
        with self.assertRaises(PermissionError):
            session.call("missing")
        self.assertEqual(session.audit[0].status, "denied")
        self.assertEqual(session.calls_used, 0)

    def test_disallowed_call_does_not_execute_handler(self):
        calls = []
        self.registry.register("tracked", lambda: calls.append(1))
        session = self.session()
        with self.assertRaises(PermissionError):
            session.call("tracked")
        self.assertEqual(calls, [])

    def test_budget_blocks_before_handler_executes(self):
        calls = []
        self.registry.register("tracked", lambda: calls.append(1))
        session = self.session(allowed={"tracked"}, budget=1)
        session.call("tracked")
        with self.assertRaises(PermissionError):
            session.call("tracked")
        self.assertEqual(calls, [1])
        self.assertEqual([e.status for e in session.audit], ["succeeded", "denied"])

    def test_failed_tool_consumes_budget_and_records_failure(self):
        session = self.session(budget=1)
        with self.assertRaises(ValueError):
            session.call("summarize_prices", prices=[0, 1])
        self.assertEqual(session.calls_used, 1)
        self.assertEqual(session.audit[0].status, "failed")
        with self.assertRaises(PermissionError):
            session.call("summarize_prices", prices=[1, 2])

    def test_duplicate_registration_does_not_replace_original(self):
        with self.assertRaises(ValueError):
            self.registry.register("summarize_prices", lambda **_: None)
        result = self.session().call("summarize_prices", prices=[1, 2])
        self.assertEqual(result.total_return, 1.0)

    def test_invalid_session_configuration(self):
        for budget in (-1, True, 1.5):
            with self.subTest(budget=budget):
                with self.assertRaises(ValueError):
                    self.session(budget=budget)
        with self.assertRaises(ValueError):
            ToolSession(self.registry, task_id="", max_calls=1)
