import importlib.util
import json
import subprocess
import sys
import unittest


@unittest.skipUnless(importlib.util.find_spec("deepagents"), "install agent dependencies")
class AgentDemoTest(unittest.TestCase):
    def test_demo_explicit_approval(self):
        output = subprocess.run(
            [sys.executable, "-m", "examples.m1_demo", "--decision", "approve"],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(output.stdout)
        self.assertEqual(data["before"]["calls_used"], 0)
        self.assertEqual(data["after"]["calls_used"], 1)
        self.assertEqual(data["after"]["status"], "succeeded")
        self.assertEqual(data["result"]["max_drawdown"], 0.25)

    def test_demo_explicit_rejection(self):
        output = subprocess.run(
            [sys.executable, "-m", "examples.m1_demo", "--decision", "reject"],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(output.stdout)
        self.assertEqual(data["after"]["calls_used"], 0)
        self.assertIsNone(data["result"])
