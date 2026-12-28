import unittest
from datetime import date
from decimal import Decimal as D, localcontext, ROUND_DOWN

from quant_harness.quant.market import Bar, Instrument, MarketSnapshot
from quant_harness.quant.backtest import (
    BacktestConfig, BacktestRequest, StrategySpec, run_backtest,
)


def market(rows):
    return MarketSnapshot(Instrument("TEST", "USD"), "synthetic",
        tuple(Bar(date(2024, 1, i + 1), op, max(op, close), min(op, close), close, vol)
              for i, (op, close, vol) in enumerate(rows)))


def execute(rows, strategy=None, config=None):
    return run_backtest(BacktestRequest(market(rows), strategy or StrategySpec("buy-hold"),
        config or BacktestConfig("1000", "0", "0", "100")))


class BacktestTest(unittest.TestCase):
    def test_next_open_execution_and_no_last_bar_fill(self):
        report = execute([(10, 20, 10000), (30, 40, 10000), (50, 60, 10000)])
        trade, = report.trades
        self.assertEqual(trade.signal_date, date(2024, 1, 1))
        self.assertEqual(trade.fill_date, date(2024, 1, 2))
        self.assertEqual(trade.price, D("30"))
        self.assertEqual(trade.quantity, 33)
        self.assertEqual(report.final_equity, D("1990"))
        self.assertAlmostEqual(report.total_return, 0.99)
        self.assertEqual(report.ending_shares, 33)

    def test_cost_and_cash_constraint(self):
        report = execute([(100, 100, 10000), (100, 100, 10000)],
            config=BacktestConfig("1000", "10", "100", "100"))
        trade, = report.trades
        self.assertEqual(trade.price, D("101"))
        self.assertEqual(trade.quantity, 9)
        self.assertEqual(trade.fee, D("0.91"))
        self.assertEqual(report.total_fees, D("0.91"))
        self.assertEqual(report.total_slippage, D("9"))
        self.assertEqual(report.final_equity, D("990.09"))
        self.assertAlmostEqual(report.max_drawdown, 0.00991)
        self.assertGreaterEqual(report.ending_cash, 0)

    def test_sma_warmup_and_sell_next_open(self):
        rows = [(10, 10, 10000), (20, 20, 10000), (30, 5, 10000), (4, 4, 10000)]
        report = execute(rows, StrategySpec("sma-cross", 1, 2))
        buy, sell = report.trades
        self.assertEqual((buy.side, sell.side), ("buy", "sell"))
        self.assertEqual((buy.fill_date.day, sell.fill_date.day), (3, 4))
        self.assertEqual(sell.quantity, buy.quantity)
        self.assertEqual(report.ending_shares, 0)
        self.assertEqual(report.final_equity, D("142"))
        self.assertAlmostEqual(report.max_drawdown, 0.858)

    def test_fill_quantity_uses_previous_volume_not_future_bar_volume(self):
        config = BacktestConfig("1000", "0", "0", "10")
        a = execute([(10, 10, 20), (10, 20, 1)], config=config)
        b = execute([(10, 10, 20), (10, 99, 999999)], config=config)
        self.assertEqual(a.trades[0].quantity, 2)
        self.assertEqual(a.trades[0].quantity, b.trades[0].quantity)
        self.assertEqual(a.trades[0].price, b.trades[0].price)

    def test_sma_last_signal_cannot_fill(self):
        report = execute([(10, 10, 1000), (20, 20, 1000)],
                         StrategySpec("sma-cross", 1, 2))
        self.assertFalse(report.trades)
        self.assertEqual(report.final_equity, D("1000"))

    def test_experiment_identity_and_reproducibility(self):
        request = BacktestRequest(market([(10, 10, 1000), (10, 12, 1000)]),
                                  StrategySpec("buy-hold"), BacktestConfig())
        restored = BacktestRequest.from_payload(request.payload())
        self.assertEqual(restored, request)
        first = run_backtest(request)
        self.assertEqual(first.payload(), run_backtest(restored).payload())
        changed = BacktestRequest(request.snapshot, request.strategy, BacktestConfig("999"))
        self.assertNotEqual(request.experiment_id, changed.experiment_id)
        self.assertEqual(first.dataset_hash, request.snapshot.dataset_hash)
        self.assertEqual(first.experiment_id, request.experiment_id)

    def test_independent_of_caller_decimal_context(self):
        request = BacktestRequest(market([(10, 10, 1000), (10, 12, 1000)]),
                                  StrategySpec("buy-hold"), BacktestConfig())
        expected = run_backtest(request).payload()
        with localcontext() as ctx:
            ctx.prec = 3
            ctx.rounding = ROUND_DOWN
            self.assertEqual(run_backtest(request).payload(), expected)

    def test_invalid_configs_and_strategies(self):
        for cfg in (("0", 0, 0, 10), ("1000", -1, 0, 10),
                    ("1000", 0, "10000", 10), ("1000", 0, 0, "101")):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                BacktestConfig(*cfg)
        for params in (("unknown",), ("sma-cross", 3, 2), ("sma-cross", 0, 5)):
            with self.subTest(params=params), self.assertRaises(ValueError):
                StrategySpec(*params)

    def test_flat_returns_sharpe_undefined(self):
        report = execute([(10, 10, 1000), (10, 10, 1000)])
        self.assertIsNone(report.sharpe)
        self.assertEqual(report.total_return, 0)
