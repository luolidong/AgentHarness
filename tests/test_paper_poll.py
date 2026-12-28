import tempfile
import unittest
from datetime import date
from pathlib import Path

from test_paper import plan
from quant_harness.quant.paper import PaperStore
from quant_harness.quant.paper_poll import PaperPoller


class PollTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "daily.csv"
        self.store = PaperStore(self.root / "paper.sqlite", plan())
        self.store.enable()

    def write(self, count):
        self.path.write_text("date,open,high,low,close,volume\n" +
            "".join(f"2024-01-{i:02},10,10,10,10,1000\n" for i in range(1, count + 1)))

    def test_poll_restarts_and_records_heartbeat(self):
        self.write(2)
        poll = PaperPoller(self.store, self.path)
        self.assertEqual(poll.run_once(as_of=date(2024, 1, 3)), 2)
        self.assertEqual(poll.run_once(as_of=date(2024, 1, 3)), 0)
        self.write(3)
        reopened = PaperStore(self.store.path)
        self.assertEqual(PaperPoller(reopened, self.path).run_once(as_of=date(2024, 1, 4)), 1)
        report = reopened.report()
        self.assertEqual(report["observations"], 3)
        self.assertEqual(len(report["fills"]), 1)
        self.assertEqual(report["last_poll"]["event"], "poll_succeeded")
        self.assertEqual(report["last_poll"]["reason"], "processed=1")
        self.assertEqual(sum(e["event"] == "poll_succeeded" for e in report["events"]), 3)

    def test_unclosed_or_missing_input_fails_without_trading(self):
        self.write(3)
        poll = PaperPoller(self.store, self.path)
        with self.assertRaises(ValueError):
            poll.run_once(as_of=date(2024, 1, 3))
        self.assertEqual(self.store.report()["observations"], 0)
        self.assertEqual(self.store.report()["last_poll"]["event"], "poll_failed")
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            poll.run_once(as_of=date(2024, 1, 4))
        self.assertEqual(self.store.report()["observations"], 0)
