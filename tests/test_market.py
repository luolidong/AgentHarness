import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from quant_harness.quant.market import (
    Bar, CsvBarProvider, Instrument, MarketSnapshot, SnapshotStore,
)


def bar(day=1, op="10", high="12", low="9", close="11", volume=1000):
    return Bar(date(2024, 1, day), op, high, low, close, volume)


def snapshot(*bars, source="synthetic"):
    return MarketSnapshot(Instrument("TEST", "USD"), source, tuple(bars))


class MarketTest(unittest.TestCase):
    def test_decimal_and_source_canonical_hash(self):
        a = snapshot(bar(), bar(2))
        b = snapshot(bar(op="10.0"), bar(2, op=Decimal("10.000")))
        self.assertEqual(a.dataset_hash, b.dataset_hash)
        self.assertEqual(a.bars[0].open, Decimal("10"))
        self.assertNotEqual(a.dataset_hash, snapshot(bar(), bar(2), source="other").dataset_hash)
        self.assertNotEqual(a.dataset_hash, snapshot(bar(), bar(2, close="10")).dataset_hash)
        self.assertEqual(MarketSnapshot.from_payload(a.payload()), a)

    def test_invalid_ohlcv_and_instrument(self):
        for kwargs in ({"op": "NaN"}, {"close": "0"}, {"high": "10"},
                       {"low": "11"}, {"volume": -1}, {"volume": 0},
                       {"volume": True}, {"volume": 1.5}, {"op": "0.000000001"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                bar(**kwargs)
        with self.assertRaises(ValueError):
            Instrument("TEST", "usd")
        with self.assertRaises(ValueError):
            Instrument("../TEST", "USD")

    def test_duplicate_out_of_order_or_insufficient_bars_rejected(self):
        for bars in ((bar(),), (bar(), bar()), (bar(2), bar())):
            with self.subTest(bars=bars), self.assertRaises(ValueError):
                snapshot(*bars)

    def test_csv_import_preserves_session_and_rejects_bad_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "prices.csv"
            header = "date,open,high,low,close,volume\n"
            valid = "2024-01-02,10,12,9,11,1000\n2024-01-03,11,13,10,12,1200\n"
            p.write_text(header + valid)
            loaded = CsvBarProvider(p, source="test-fixture").load(Instrument("TEST", "USD"))
            self.assertEqual(loaded.bars[0].session, date(2024, 1, 2))
            self.assertEqual(loaded.bars[1].volume, 1200)
            self.assertEqual(loaded.source, "test-fixture")
            for invalid in (
                header + valid + "2024-01-03,11,13,10,12,1200\n",
                header + valid + "2024-01-04,11,13,10,NaN,1200\n",
                header + valid + "2024-01-04,11,13,10,12,1.5\n",
                header + valid + "2024-01-04,11,13,10,12,1200,extra\n",
                "date,close\n2024-01-02,10\n",
            ):
                p.write_text(invalid)
                with self.assertRaises(ValueError):
                    CsvBarProvider(p, source="test-fixture").load(Instrument("TEST", "USD"))

    def test_snapshot_store_roundtrip_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            market = snapshot(bar(), bar(2))
            store = SnapshotStore(tmp)
            key = store.save(market)
            self.assertEqual(key, market.dataset_hash)
            self.assertEqual(store.save(market), key)
            self.assertEqual(SnapshotStore(tmp).load(key), market)
            with self.assertRaises(ValueError):
                store.load("../outside")
            p = Path(tmp) / (key + ".json")
            p.write_text('{"invalid":true}')
            with self.assertRaises(ValueError):
                store.load(key)
            with self.assertRaises(ValueError):
                store.save(market)
