import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class PaperCliTest(unittest.TestCase):
    def call(self, *args, check=True):
        return subprocess.run([sys.executable, "-m", "examples.m4_paper", *args],
                              text=True, capture_output=True, check=check)

    def test_35_session_replay_demo(self):
        report = json.loads(self.call("demo").stdout)
        self.assertEqual(report["observations"], 35)
        self.assertTrue(report["reconciliation"]["ok"])
        self.assertGreater(len(report["fills"]), 0)

    def test_persistent_commands_and_duplicate_poll(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            db = str(root / "paper.sqlite")
            csv = root / "daily.csv"
            csv.write_text("date,open,high,low,close,volume\n"
                           "2024-01-01,10,10,10,10,1000\n"
                           "2024-01-02,10,10,10,10,1000\n")
            initial = json.loads(self.call("init", "--db", db, "--symbol", "TEST",
                "--currency", "USD", "--source", "synthetic", "--cash", "1000",
                "--target-pct", "50", "--max-order-notional", "1000",
                "--max-position-pct", "75", "--max-drawdown-pct", "25").stdout)
            self.assertEqual(initial["mode"], "paused")
            self.call("enable", "--db", db)
            first = json.loads(self.call("sync", "--db", db, "--csv", str(csv)).stdout)
            self.assertEqual(first["processed"], 2)
            again = json.loads(self.call("watch", "--db", db, "--csv", str(csv),
                                         "--cycles", "1").stdout)
            self.assertEqual(again["processed"], 0)
            report = json.loads(self.call("status", "--db", db).stdout)
            self.assertEqual(len(report["fills"]), 1)
            self.assertTrue(json.loads(self.call("reconcile", "--db", db).stdout)["ok"])
            self.call("pause", "--db", db)
            self.assertEqual(json.loads(self.call("status", "--db", db).stdout)["mode"], "paused")

    def test_poll_invalid_csv_exits_nonzero_without_fills(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            db = str(root / "paper.sqlite")
            self.call("init", "--db", db, "--symbol", "TEST", "--currency", "USD",
                      "--source", "synthetic", "--cash", "1000", "--target-pct", "50",
                      "--max-order-notional", "1000", "--max-position-pct", "75",
                      "--max-drawdown-pct", "25")
            self.call("enable", "--db", db)
            failed = self.call("sync", "--db", db, "--csv", str(root / "missing.csv"), check=False)
            self.assertNotEqual(failed.returncode, 0)
            report = json.loads(self.call("status", "--db", db).stdout)
            self.assertEqual(report["fills"], [])
            self.assertEqual(report["last_poll"]["event"], "poll_failed")
