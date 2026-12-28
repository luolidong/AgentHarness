import json
import subprocess
import sys
import unittest


class CLITest(unittest.TestCase):
    def test_offline_research_demo(self):
        output = subprocess.run(
            [sys.executable, "-m", "quant_harness"],
            check=True, capture_output=True, text=True,
        )
        result = json.loads(output.stdout)
        self.assertEqual(result["data_source"], "synthetic")
        self.assertEqual(result["mode"], "research_only")
        self.assertAlmostEqual(result["metrics"]["total_return"], 0.1)
        self.assertAlmostEqual(result["metrics"]["max_drawdown"], 0.25)
        self.assertEqual(result["metrics"]["observations"], 4)
        self.assertEqual(result["audit"][0]["status"], "succeeded")
        self.assertNotIn("prices", result["audit"][0])
