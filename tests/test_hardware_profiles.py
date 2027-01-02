import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from fakes import load_module  # noqa: E402

hardware_profiles = load_module("hardware_profiles")


class TestSocTaper(unittest.TestCase):
    def setUp(self):
        self.profile = hardware_profiles.PYLONTECH_PROFILES["US5000"]

    def test_high_soc_tapers_charge_power_down(self):
        p_mid = self.profile.max_charge_power_w(modules=2, temp_c=25.0, soc=50.0)
        p_high = self.profile.max_charge_power_w(modules=2, temp_c=25.0, soc=95.0)
        self.assertLess(p_high, p_mid)

    def test_full_soc_tapers_to_min_factor(self):
        p_mid = self.profile.max_charge_power_w(modules=2, temp_c=25.0, soc=50.0)
        p_full = self.profile.max_charge_power_w(modules=2, temp_c=25.0, soc=100.0)
        self.assertAlmostEqual(
            p_full / p_mid, hardware_profiles.SOC_TAPER_MIN_FACTOR, places=3
        )

    def test_below_taper_start_no_reduction(self):
        p_low = self.profile.max_charge_power_w(modules=2, temp_c=25.0, soc=50.0)
        p_at_start = self.profile.max_charge_power_w(
            modules=2, temp_c=25.0, soc=hardware_profiles.SOC_TAPER_START_PCT
        )
        self.assertEqual(p_low, p_at_start)

    def test_discharge_power_unaffected_by_soc(self):
        # max_discharge_power_w has no soc argument -- confirms it stayed
        # untouched by the charge-side taper addition.
        p = self.profile.max_discharge_power_w(modules=2, temp_c=25.0)
        self.assertGreater(p, 0)


if __name__ == "__main__":
    unittest.main()
