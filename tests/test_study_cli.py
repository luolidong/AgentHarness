import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

class StudyCliTest(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "examples.m3_study", *args],
                              capture_output=True, text=True, check=True)

    def test_demo_reproducible(self):
        first = json.loads(self.cli().stdout)
        self.assertEqual(first["fold_count"], 2)
        self.assertEqual(first, json.loads(self.cli().stdout))

    def test_csv_requires_authorized_metadata_and_runs(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "history.csv"
            path.write_text("date,open,high,low,close,volume\n" +
                "".join(f"2024-01-{i:02},10,10,10,10,1000\n" for i in range(1, 13)))
            report = json.loads(self.cli("--csv", str(path), "--symbol", "TEST", "--currency",
                "USD", "--source", "synthetic fixture", "--strategy", "buy-hold",
                "--train-bars", "4", "--test-bars", "4").stdout)
            self.assertEqual(report["fold_count"], 2)
            invalid = subprocess.run([sys.executable, "-m", "examples.m3_study", "--csv", str(path)],
                                     capture_output=True, text=True)
            self.assertNotEqual(invalid.returncode, 0)
