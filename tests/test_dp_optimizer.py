import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from fakes import load_module  # noqa: E402

dp_optimizer = load_module("dp_optimizer")


class TestDpOptimizerClassification(unittest.TestCase):
    def test_negative_price_charges_from_grid(self):
        prices = [-0.05] + [0.25] * 23
        load = [0.3] * 24
        sustainability = [0.0] * 24
        results, _ = dp_optimizer.solve(
            prices, load, sustainability, start_soc=50.0, cap_kwh=10.0, eta=0.95,
            max_power_kw=5.0, min_soc=10.0, max_soc=100.0, wear_coeff_eur=5.0,
        )
        self.assertEqual(results[0].target_mode, dp_optimizer.MODE_CHARGE_GRID)

    def test_isolated_expensive_peak_sells(self):
        # feed_in_eur volgt hier de prijspiek (bv. Zonneplan's dynamische
        # return_price) -- selling levert anders alleen het vaste/lage
        # terugleveringstarief op, ongeacht hoe duur inkoop is.
        prices = [0.10] * 10 + [1.50] + [0.10] * 13
        feed_in = [0.08] * 10 + [1.50] + [0.08] * 13
        load = [0.3] * 24
        sustainability = [0.0] * 24
        results, _ = dp_optimizer.solve(
            prices, load, sustainability, start_soc=90.0, cap_kwh=10.0, eta=0.95,
            max_power_kw=5.0, min_soc=10.0, max_soc=100.0, wear_coeff_eur=1.0,
            feed_in_eur=feed_in,
        )
        self.assertEqual(results[10].target_mode, dp_optimizer.MODE_DISCHARGE_SELL)

    def test_flat_prices_at_min_soc_stays_idle(self):
        # Round-trip loss (eta<1) plus wear cost make charge-then-discharge-
        # later strictly worse than doing nothing at a flat price, so with no
        # existing charge to spend (start_soc == min_soc) IDLE is optimal
        # throughout -- no cycling for the sake of it.
        prices = [0.25] * 24
        load = [0.3] * 24
        sustainability = [0.0] * 24
        results, _ = dp_optimizer.solve(
            prices, load, sustainability, start_soc=10.0, cap_kwh=10.0, eta=0.95,
            max_power_kw=5.0, min_soc=10.0, max_soc=100.0, wear_coeff_eur=5.0,
        )
        modes = {r.target_mode for r in results}
        self.assertEqual(modes, {dp_optimizer.MODE_IDLE})

    def test_soc_floor_ceiling_bracket_the_step(self):
        prices = [-0.05] + [0.25] * 23
        load = [0.3] * 24
        sustainability = [0.0] * 24
        results, _ = dp_optimizer.solve(
            prices, load, sustainability, start_soc=50.0, cap_kwh=10.0, eta=0.95,
            max_power_kw=5.0, min_soc=10.0, max_soc=100.0, wear_coeff_eur=5.0,
            soc_step=1.0,
        )
        first = results[0]
        self.assertLessEqual(first.soc_floor, 50.0 + 0.5)
        self.assertGreaterEqual(first.soc_ceiling, first.target_soc - 0.5)


if __name__ == "__main__":
    unittest.main()
