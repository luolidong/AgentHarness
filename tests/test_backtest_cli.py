import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class BacktestCliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "examples.m2_backtest", *args],
                              capture_output=True, text=True, check=True)

    def test_synthetic_demo(self):
        result = json.loads(self.run_cli().stdout)
        self.assertEqual(result["symbol"], "DEMO")
        self.assertGreater(len(result["equity_curve"]), 1)
        self.assertEqual(result, json.loads(self.run_cli().stdout))

    def test_authorized_csv_and_snapshot(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            csv = root / "input.csv"
            csv.write_text("date,open,high,low,close,volume\n"
                           "2024-01-02,10,10,10,10,1000\n"
                           "2024-01-03,10,12,10,12,1000\n")
            result = json.loads(self.run_cli(
                "--csv", str(csv), "--source", "synthetic test",
                "--symbol", "TEST", "--currency", "USD", "--cash", "1000",
                "--commission-bps", "0", "--slippage-bps", "0",
                "--participation-pct", "100", "--snapshot-dir", str(root / "snapshots")
            ).stdout)
            self.assertEqual(result["final_equity"], "1200")
            self.assertTrue((root / "snapshots" / (result["dataset_hash"] + ".json")).is_file())
