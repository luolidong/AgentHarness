import unittest
from datetime import date, timedelta

from quant_harness.quant.backtest import BacktestConfig, StrategySpec
from quant_harness.quant.market import Bar, Instrument, MarketSnapshot
from quant_harness.quant.study import StudyRequest, EvaluationGate, run_study


def snapshot(prices):
    return MarketSnapshot(Instrument("DEMO", "USD"), "synthetic",
        tuple(Bar(date(2024, 1, 1) + timedelta(days=i), p, p, p, p, 10000)
              for i, p in enumerate(prices)))


def request(prices=None, **kwargs):
    defaults = dict(snapshot=snapshot(prices or [10, 9, 8, 7, 10, 11, 12, 13, 10, 9, 8, 7]),
                    candidates=(StrategySpec("buy-hold"), StrategySpec("sma-cross", 1, 2)),
                    config=BacktestConfig("1000", "0", "0", "100"),
                    train_bars=4, test_bars=4,
                    gate=EvaluationGate("0", "0.5", "0.5", 1))
    defaults.update(kwargs)
    return StudyRequest(**defaults)


class StudyTest(unittest.TestCase):
    def test_disjoint_test_windows_and_train_only_selection(self):
        result = run_study(request())
        first, second = result["folds"]
        self.assertEqual(first["train_range"], ["2024-01-01", "2024-01-04"])
        self.assertEqual(first["test_range"], ["2024-01-05", "2024-01-08"])
        self.assertEqual(second["train_range"], ["2024-01-05", "2024-01-08"])
        self.assertEqual(second["test_range"], ["2024-01-09", "2024-01-12"])
        self.assertEqual(first["selected"]["name"], "sma-cross")
        self.assertEqual(second["selected"]["name"], "buy-hold")
        # Changed future test prices cannot change first training scores or winner.
        altered = run_study(request([10, 9, 8, 7, 100, 90, 80, 70, 60, 50, 40, 30]))
        self.assertEqual(altered["folds"][0]["training"], first["training"])
        self.assertEqual(altered["folds"][0]["selected"], first["selected"])

    def test_test_starts_flat_and_stresses_do_not_reselect(self):
        plan = request(candidates=(StrategySpec("buy-hold"),))
        result = run_study(plan)
        first = result["folds"][0]
        trade = first["out_of_sample"]["trades"][0]
        self.assertEqual(trade["signal_date"], "2024-01-05")
        self.assertEqual(trade["fill_date"], "2024-01-06")
        self.assertEqual(first["out_of_sample"]["equity_curve"][0]["shares"], 0)
        self.assertAlmostEqual(first["out_of_sample"]["total_return"], 0.18)
        stress = first["stress"]
        self.assertEqual(set(stress), {"higher_cost", "thin_liquidity", "price_gap"})
        self.assertGreater(float(stress["higher_cost"]["total_fees"]), 0)
        self.assertLess(stress["price_gap"]["total_return"], first["out_of_sample"]["total_return"])
        for scenario in stress.values():
            self.assertEqual(scenario["strategy"], first["selected"])

    def test_independent_gate_and_failed_research_record(self):
        report = run_study(request(candidates=(StrategySpec("buy-hold"),),
                                   gate=EvaluationGate("0.99", "0.01", "0.01", 20)))
        self.assertFalse(report["evaluation"]["passed"])
        failed = {c["name"] for c in report["evaluation"]["checks"] if not c["passed"]}
        self.assertEqual(failed, {"mean_oos_return", "worst_oos_drawdown",
                                  "worst_stress_drawdown", "oos_fills"})
        self.assertEqual(report["evaluation"]["observed"]["oos_fills"], 2)

    def test_determinism_identity_and_tail(self):
        plan = request(prices=[10] * 13)
        self.assertEqual(StudyRequest.from_payload(plan.payload()), plan)
        self.assertEqual(run_study(plan), run_study(StudyRequest.from_payload(plan.payload())))
        self.assertEqual(run_study(plan)["unused_tail_bars"], 1)
        self.assertNotEqual(plan.study_id, request(prices=[10] * 13,
            gate=EvaluationGate("0.1", "0.5", "0.5", 1)).study_id)

    def test_invalid_or_unbounded_plans(self):
        for kwargs in ({"train_bars": 2}, {"test_bars": 2}, {"train_bars": 8},
                       {"candidates": (StrategySpec("buy-hold"), StrategySpec("buy-hold"))},
                       {"candidates": (StrategySpec("sma-cross", 2, 5),)},
                       {"config": BacktestConfig("1000", "1000", "1000", "100")},
                       {"candidates": ()}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                request(**kwargs)
        with self.assertRaises(ValueError):
            EvaluationGate("0", "1.1", "0.5", 1)
