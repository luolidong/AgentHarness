import unittest

from quant_harness.quant.metrics import summarize_prices


class MetricsTest(unittest.TestCase):
    def test_total_return_drawdown_after_a_peak(self):
        result = summarize_prices([100, 120, 90, 110])
        self.assertEqual(result.observations, 4)
        self.assertAlmostEqual(result.total_return, 0.10)
        self.assertAlmostEqual(result.max_drawdown, 0.25)

    def test_monotonic_growth_has_no_drawdown(self):
        self.assertEqual(summarize_prices([1, 2, 3]).max_drawdown, 0.0)

    def test_loss(self):
        self.assertAlmostEqual(summarize_prices([100, 80]).total_return, -0.20)

    def test_invalid_prices(self):
        for prices in ([], [100], [0, 1], [1, -2], [1, float("nan")],
                       [1, float("inf")], [1, "2"], [True, 2], [1e-300, 1e300]):
            with self.subTest(prices=prices):
                with self.assertRaises(ValueError):
                    summarize_prices(prices)
