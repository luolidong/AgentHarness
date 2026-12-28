import json
import subprocess
import sys
import unittest


class HarnessCliTest(unittest.TestCase):
    def run_demo(self, plugin, decision):
        return json.loads(subprocess.check_output(
            [sys.executable, "-m", "examples.general_harness", "--plugin", plugin,
             "--decision", decision], text=True))

    def test_two_plugins_same_cli(self):
        support = self.run_demo("support", "approve")
        quant = self.run_demo("quant", "approve")
        self.assertEqual(support["result"]["total"], 1)
        self.assertAlmostEqual(quant["result"]["total_return"], .1)
        for report in [support, quant]:
            self.assertEqual(report["after"]["status"], "succeeded")
            self.assertEqual(report["after"]["calls_used"], 1)
        self.assertEqual(self.run_demo("quant", "reject")["after"]["calls_used"], 0)

    def test_support_runs_without_quant_imports(self):
        script = """
import sys
class BlockQuant:
    def find_spec(self, fullname, *args):
        if fullname.startswith("quant_harness"):
            raise ImportError("quant dependency is forbidden")
sys.meta_path.insert(0, BlockQuant())
from examples.general_harness import main
main(["--plugin", "support", "--decision", "approve"])
"""
        report = json.loads(subprocess.check_output([sys.executable, "-c", script], text=True))
        self.assertEqual(report["result"]["total"], 1)
