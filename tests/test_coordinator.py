"""Coordinator-tests voor BatteryCoordinator (sensor.py).

sensor.py importeert echte homeassistant.*-modules (SensorEntity e.d.), dus
deze module heeft het 'homeassistant' pip-pakket nodig om te kunnen draaien.
Dat hoort hier niet als test-dependency bij te komen (de integratie zelf
draait altijd binnen een HA-core die het al meelevert) -- als het ontbreekt
(bv. in een losse dev-sandbox) slaat deze hele module zichzelf over i.p.v.
te falen.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeHass  # noqa: E402

try:
    import homeassistant  # noqa: F401
    HAS_HA = True
except ImportError:
    HAS_HA = False

if HAS_HA:
    REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, REPO_ROOT)
    from custom_components.sim_3phase_battery import sensor as sensor_mod
    from custom_components.sim_3phase_battery import dp_optimizer


def _base_config():
    return {
        "battery_model": "US5000",
        "inverter_model": "MultiPlus-II 48/5000",
        "battery_modules": 2,
        "min_soc": 10.0,
        "l1_import_kw": "sensor.l1_import",
        "l1_export_kw": "sensor.l1_export",
        "l2_import_kw": "sensor.l2_import",
        "l2_export_kw": "sensor.l2_export",
        "l3_import_kw": "sensor.l3_import",
        "l3_export_kw": "sensor.l3_export",
        "fuse_ampere": 25.0,
        "fuse_safety_pct": 90.0,
    }


def _make_coordinator(hass, config=None):
    return sensor_mod.BatteryCoordinator(hass, config or _base_config(), "test_entry")


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestDispatchSelfConsume(unittest.TestCase):
    def setUp(self):
        self.c = _make_coordinator(FakeHass())

    def test_balanced_house_no_discharge(self):
        # L1 importeert 1000W, L2+L3 exporteren samen evenveel -> huis-totaal
        # ~0. Saldering betekent: geen eigenverbruik-ontlading nodig, ook al
        # importeert L1 zelf wel.
        targets = self.c._dispatch_self_consume(
            p_net_phases=[1000.0, -500.0, -500.0], p_net_real=0.0,
            inv_max_per_phase=4000.0, max_discharge_w=12000.0,
        )
        self.assertEqual(targets, [0.0, 0.0, 0.0])

    def test_positive_total_distributes_over_importing_phases_only(self):
        # L1 importeert 900W, L2 importeert 300W, L3 exporteert 200W.
        # Huis-totaal = 900+300-200 = 1000W. Alleen L1/L2 mogen ontladen,
        # naar rato van hun aandeel in de totale import (900+300=1200).
        targets = self.c._dispatch_self_consume(
            p_net_phases=[900.0, 300.0, -200.0], p_net_real=1000.0,
            inv_max_per_phase=4000.0, max_discharge_w=12000.0,
        )
        self.assertEqual(targets[2], 0.0)
        self.assertAlmostEqual(targets[0], 1000.0 * (900.0 / 1200.0), places=3)
        self.assertAlmostEqual(targets[1], 1000.0 * (300.0 / 1200.0), places=3)

    def test_never_exceeds_per_phase_inverter_limit(self):
        # Alle 3 fasen importeren zwaar; totaal ruim boven wat 1 fase aankan.
        # Geen enkele fase mag boven zijn eigen omvormer-/pack-limiet komen,
        # het overschot wordt herverdeeld naar fasen met nog headroom.
        targets = self.c._dispatch_self_consume(
            p_net_phases=[5000.0, 5000.0, 5000.0], p_net_real=15000.0,
            inv_max_per_phase=4000.0, max_discharge_w=9000.0,
        )
        per_phase_limit = min(4000.0, 9000.0 / 3)
        for t in targets:
            self.assertLessEqual(t, per_phase_limit + 1e-6)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestDispatchSolarCharge(unittest.TestCase):
    def setUp(self):
        self.c = _make_coordinator(FakeHass())

    def test_phase_imbalance_is_capped_to_house_wide_surplus(self):
        # Zon zit alleen op L3 (exporteert lokaal 451W), L1/L2 importeren voor
        # eigen verbruik (46W + 111W) -- huis-breed is er maar 451-46-111=294W
        # overschot. Zonder budget-deling zou L3 alleen al 451W laden en
        # blijven L1/L2 gewoon importeren: per saldo meer laden dan er
        # daadwerkelijk wordt teruggeleverd, met het verschil van het net.
        p_net_phases = [46.0, 111.0, -451.0]
        p_net_real = sum(p_net_phases)
        house_has_solar_surplus = p_net_real < -10.0
        budget_w = abs(p_net_real) if house_has_solar_surplus else 0.0
        total_charged = 0.0
        for i, p_phase in enumerate(p_net_phases):
            charged, budget_w = self.c._dispatch_solar_charge(
                i, p_phase, house_has_solar_surplus, soc=50.0, charge_ceiling=99.0,
                max_charge_w=12000.0, inv_max_per_phase=4000.0, dt=1.0, budget_w=budget_w,
            )
            if charged is not None:
                total_charged += charged
        self.assertLessEqual(total_charged, abs(p_net_real) + 1e-6)

    def test_not_applicable_returns_none_and_unchanged_budget(self):
        charged, budget_w = self.c._dispatch_solar_charge(
            0, p_phase=100.0, house_has_solar_surplus=True, soc=50.0, charge_ceiling=99.0,
            max_charge_w=12000.0, inv_max_per_phase=4000.0, dt=1.0, budget_w=200.0,
        )
        self.assertIsNone(charged)
        self.assertEqual(budget_w, 200.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestRampAntiFlapper(unittest.TestCase):
    def test_discharge_ramp_limits_step_per_cycle(self):
        c = _make_coordinator(FakeHass())
        dt = 1.0
        max_step = sensor_mod.CHARGE_RAMP_W_PER_S * dt
        target = max_step * 3  # ver boven 2 stappen, zodat de rampbegrenzing bindend blijft
        first = c._ramp_discharge(0, target, dt)
        self.assertAlmostEqual(first, max_step)
        second = c._ramp_discharge(0, target, dt)
        self.assertAlmostEqual(second, max_step * 2)

    def test_charge_and_discharge_ramps_are_independent(self):
        c = _make_coordinator(FakeHass())
        c._ramp_charge(0, 2000.0, 1.0)
        self.assertEqual(c._discharge_ramp_w[0], 0.0)
        self.assertGreater(c._charge_ramp_w[0], 0.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestWindowsFromPlan(unittest.TestCase):
    def test_isolated_single_step_gap_is_merged(self):
        c = _make_coordinator(FakeHass())
        c._plan_step_hours = 0.25
        step = timedelta(hours=0.25)
        base = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        plan = {}
        # 3 kwartieren CHARGE_GRID, dan 1 kwartier IDLE (ruis), dan nog 2
        # kwartieren CHARGE_GRID -- moet als één aaneengesloten venster tonen.
        for i, mode in enumerate(
            [dp_optimizer.MODE_CHARGE_GRID] * 3
            + [dp_optimizer.MODE_IDLE]
            + [dp_optimizer.MODE_CHARGE_GRID] * 2
        ):
            plan[base + i * step] = {"target_mode": mode}
        c._set_plan(plan)
        result = c._windows_from_plan()
        self.assertEqual(result.count("⚡"), 1)

    def test_isolated_single_step_window_is_dropped(self):
        # Eén kwartier DISCHARGE_SELL, geïsoleerd tussen twee CHARGE_GRID-
        # stukken -- ruis van een andere strategie, geen eigen venster waard.
        c = _make_coordinator(FakeHass())
        c._plan_step_hours = 0.25
        step = timedelta(hours=0.25)
        base = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        plan = {
            base: {"target_mode": dp_optimizer.MODE_CHARGE_GRID},
            base + step: {"target_mode": dp_optimizer.MODE_DISCHARGE_SELL},
            base + 2 * step: {"target_mode": dp_optimizer.MODE_CHARGE_GRID},
        }
        c._set_plan(plan)
        result = c._windows_from_plan()
        self.assertNotIn("💶", result)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestHandleP1UpdateFuseProtection(unittest.TestCase):
    def test_heavy_l1_import_blocks_charge_on_that_phase_only(self):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "6.0")
        hass.states.set("sensor.l1_export", "0")
        hass.states.set("sensor.l2_import", "0")
        hass.states.set("sensor.l2_export", "0")
        hass.states.set("sensor.l3_import", "0")
        hass.states.set("sensor.l3_export", "0")
        c = _make_coordinator(hass)

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_CHARGE_GRID,
                "action_kwh": 30.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertEqual(c.data["p1"], 0.0)
        self.assertGreater(c.data["p2"], 0.0)
        self.assertGreater(c.data["p3"], 0.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestChargeGridPreemptedByEv(unittest.TestCase):
    """Netladen vanaf de DP (CHARGE_GRID) terwijl de auto ook laadt is zinloos --
    je stopt dan grid-stroom in twee accu's tegelijk. Voor die cyclus valt het
    terug op eigenverbruik (ontladen voor het overige huisverbruik) i.p.v. het
    DP-plan te volgen."""

    def test_discharges_for_house_load_instead_of_grid_charging_while_ev_charges(self):
        import asyncio

        config = _base_config()
        config["ev_charging_power_sensor"] = "sensor.ev_power"
        hass = FakeHass()
        hass.states.set("sensor.l1_import", "6.0")  # grotendeels de auto
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        hass.states.set("sensor.ev_power", "5.8")  # 5800W daarvan is de auto
        c = _make_coordinator(hass, config)

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_CHARGE_GRID,
                "action_kwh": 5.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        # Niet laden vanaf het net terwijl de auto laadt -- in plaats daarvan
        # ontladen voor het overige huisverbruik (~200W).
        self.assertLess(c.data["p1"], 0.0)
        self.assertGreater(c.data["p1"], -400.0)

    def test_still_charges_from_grid_when_ev_not_charging(self):
        import asyncio

        config = _base_config()
        config["ev_charging_power_sensor"] = "sensor.ev_power"
        hass = FakeHass()
        for i in (1, 2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        hass.states.set("sensor.ev_power", "0")
        c = _make_coordinator(hass, config)

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_CHARGE_GRID,
                "action_kwh": 30.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertGreater(c.data["p1"], 0.0)
        self.assertGreater(c.data["p2"], 0.0)
        self.assertGreater(c.data["p3"], 0.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestIdleSelfConsumeWhenArbitrageThin(unittest.TestCase):
    """Bij een DP IDLE/Vasthouden-stap is 'SoC vasthouden voor later' alleen
    zinnig als de dagprijs-spread de arbitragedrempel haalt -- anders is er
    niks om op te wachten en dekt de batterij gewoon het actuele huisverbruik."""

    def _run(self, arbitrage_actief):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "2.0")
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        c.data["arbitrage_actief"] = arbitrage_actief

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_IDLE,
                "action_kwh": 0.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())
        return c

    def test_discharges_for_house_load_when_spread_too_thin_to_bother(self):
        c = self._run(arbitrage_actief=False)
        self.assertLess(c.data["p1"], 0.0)

    def test_stays_standby_when_arbitrage_is_worth_waiting_for(self):
        c = self._run(arbitrage_actief=True)
        self.assertEqual(c.data["p1"], 0.0)
        self.assertEqual(c.data["p_total"], 0.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestUpdateGapTransparency(unittest.TestCase):
    def test_large_gap_is_logged_and_counted(self):
        import asyncio

        hass = FakeHass()
        for i in range(1, 4):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        self.assertEqual(c.data["_update_gaps_count"], 0)

        c._last_run = datetime.now() - timedelta(seconds=120)
        asyncio.run(c.handle_p1_update())

        self.assertEqual(c.data["_update_gaps_count"], 1)
        self.assertGreaterEqual(c.data["_last_update_gap_s"], 100.0)


def _hass_no_load():
    hass = FakeHass()
    for i in range(1, 4):
        hass.states.set(f"sensor.l{i}_import", "0")
        hass.states.set(f"sensor.l{i}_export", "0")
    return hass


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestModeHold(unittest.TestCase):
    def test_hold_freezes_charge_and_discharge_ignoring_solar_and_dp(self):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "0")
        hass.states.set("sensor.l1_export", "2.0")  # 2 kW PV-overschot
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        c.data["mode"] = sensor_mod.MODE_HOLD

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_CHARGE_GRID,
                "action_kwh": 10.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertEqual(c.data["p1"], 0.0)
        self.assertEqual(c.data["p2"], 0.0)
        self.assertEqual(c.data["p3"], 0.0)
        self.assertFalse(c.data["verkoop_actief"])
        self.assertFalse(c.data["peak_shaving_actief"])


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestModeSelfConsumeOnly(unittest.TestCase):
    def test_self_consume_only_ignores_dp_discharge_sell_plan(self):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "1.0")  # 1 kW huisverbruik
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        c.data["mode"] = sensor_mod.MODE_SELF_CONSUME_ONLY

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_DISCHARGE_SELL,
                "action_kwh": 5.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertLess(c.data["p1"], 0.0)
        self.assertFalse(c.data["verkoop_actief"])


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestModeDischargeOnly(unittest.TestCase):
    def test_discharges_fully_even_without_house_load(self):
        import asyncio

        c = _make_coordinator(_hass_no_load())
        c.data["mode"] = sensor_mod.MODE_DISCHARGE_ONLY
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertLess(c.data["p1"], 0.0)
        self.assertLess(c.data["p2"], 0.0)
        self.assertLess(c.data["p3"], 0.0)
        self.assertTrue(c.data["verkoop_actief"])

    def test_floor_blocks_discharge_below_max_min_soc_plus_10_and_sell_reserve(self):
        import asyncio

        c = _make_coordinator(_hass_no_load())
        c.data["mode"] = sensor_mod.MODE_DISCHARGE_ONLY
        c.data["soc"] = 25.0  # onder max(min_soc+10, sell_reserve_soc) = max(20, 30) = 30
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertEqual(c.data["p1"], 0.0)
        self.assertEqual(c.data["p2"], 0.0)
        self.assertEqual(c.data["p3"], 0.0)
        self.assertFalse(c.data["verkoop_actief"])


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestAutoDischargeSellFloor(unittest.TestCase):
    """Regressie: DISCHARGE_SELL (binnen auto/DP) krijgt nu dezelfde uniforme
    vloer als discharge_only -- een extra net tegen SoC-drift t.o.v. het
    geplande traject."""

    def _plan_discharge_sell(self, c):
        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        c._plan_step_hours = 1.0
        c._set_plan({
            now_utc: {
                "target_mode": dp_optimizer.MODE_DISCHARGE_SELL,
                "action_kwh": 5.0,
                "soc_floor": 10.0,
                "soc_ceiling": 90.0,
            }
        })

    def test_blocks_discharge_sell_below_uniform_floor(self):
        import asyncio

        c = _make_coordinator(_hass_no_load())
        self._plan_discharge_sell(c)
        c.data["soc"] = 25.0  # onder max(min_soc+10, sell_reserve_soc) = 30
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertEqual(c.data["p1"], 0.0)
        self.assertFalse(c.data["verkoop_actief"])

    def test_allows_discharge_sell_above_uniform_floor(self):
        import asyncio

        c = _make_coordinator(_hass_no_load())
        self._plan_discharge_sell(c)
        c._last_run = datetime.now() - timedelta(seconds=10)  # soc default 50 > 30

        asyncio.run(c.handle_p1_update())

        self.assertLess(c.data["p1"], 0.0)
        self.assertTrue(c.data["verkoop_actief"])


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestSelfConsumeInputsEvExclusion(unittest.TestCase):
    """De batterij mag nooit leegtrekken om de auto te laden -- de auto's
    laadvermogen wordt uit de eigenverbruik-input gehaald voordat die naar
    _dispatch_self_consume gaat."""

    def test_excludes_ev_power_proportionally(self):
        config = _base_config()
        config["ev_charging_power_sensor"] = "sensor.ev_power"
        hass = FakeHass()
        hass.states.set("sensor.ev_power", "1.5")  # 1500W, kW-eenheid net als P1
        c = _make_coordinator(hass, config)

        phases, real = c._self_consume_inputs([1000.0, 1000.0, 0.0], 2000.0)

        self.assertAlmostEqual(real, 500.0)
        self.assertAlmostEqual(phases[0], 250.0)
        self.assertAlmostEqual(phases[1], 250.0)
        self.assertEqual(phases[2], 0.0)

    def test_unconfigured_sensor_is_unchanged(self):
        c = _make_coordinator(FakeHass())  # geen ev_charging_power_sensor in config
        phases, real = c._self_consume_inputs([1000.0, 500.0], 1500.0)
        self.assertEqual(phases, [1000.0, 500.0])
        self.assertEqual(real, 1500.0)

    def test_ev_not_charging_is_unchanged(self):
        config = _base_config()
        config["ev_charging_power_sensor"] = "sensor.ev_power"
        hass = FakeHass()
        hass.states.set("sensor.ev_power", "0")
        c = _make_coordinator(hass, config)

        phases, real = c._self_consume_inputs([1000.0, 500.0], 1500.0)
        self.assertEqual(phases, [1000.0, 500.0])
        self.assertEqual(real, 1500.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestEvPlannedChargeHours(unittest.TestCase):
    def test_only_selected_slots_returned(self):
        hass = FakeHass()
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        other_hour = hour + timedelta(hours=3)
        hass.states.set("sensor.laadplan", "Gepland", attributes={
            "laadplan": [
                {"tijdstip_iso": hour.isoformat(), "geselecteerd": True},
                {"tijdstip_iso": other_hour.isoformat(), "geselecteerd": False},
            ]
        })
        c = _make_coordinator(hass)

        hours = c._ev_planned_charge_hours("sensor.laadplan")

        self.assertIn(hour, hours)
        self.assertNotIn(other_hour, hours)

    def test_empty_when_no_entity_configured(self):
        c = _make_coordinator(FakeHass())
        self.assertEqual(c._ev_planned_charge_hours(""), set())


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestApplyEvExclusionW(unittest.TestCase):
    def test_reduces_when_hour_matches(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        result = c._apply_ev_exclusion_w(2000.0, hour, {hour}, ev_max_charge_kw=1.5, base_w=300.0)
        self.assertAlmostEqual(result, 500.0)

    def test_never_drops_below_base_load(self):
        # Oud profieluur bevat de auto nog (2000W), maar het gewone huisverbruik
        # (base_w) is hoger dan wat er overblijft na aftrek van de auto -- mag
        # nooit onder base_w zakken, dat zou het huis zelf wegtrekken.
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        result = c._apply_ev_exclusion_w(2000.0, hour, {hour}, ev_max_charge_kw=1.5, base_w=800.0)
        self.assertAlmostEqual(result, 800.0)

    def test_passthrough_when_kw_zero(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        result = c._apply_ev_exclusion_w(2000.0, hour, {hour}, ev_max_charge_kw=0.0, base_w=0.0)
        self.assertEqual(result, 2000.0)

    def test_passthrough_when_hour_not_planned(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        other_hour = hour + timedelta(hours=1)
        result = c._apply_ev_exclusion_w(2000.0, hour, {other_hour}, ev_max_charge_kw=1.5, base_w=0.0)
        self.assertEqual(result, 2000.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestEvOverridesChargeGrid(unittest.TestCase):
    """De DP-planning zelf mag geen CHARGE_GRID-uur inplannen als de auto dat
    uur al zelf vanaf het net laadt -- zelfde regel als de live override."""

    def test_overridden_when_hour_is_planned_ev_slot(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        self.assertTrue(
            c._ev_overrides_charge_grid(sensor_mod.MODE_CHARGE_GRID, hour, {hour}, ev_max_charge_kw=1.5)
        )

    def test_not_overridden_when_hour_not_planned(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        other_hour = hour + timedelta(hours=1)
        self.assertFalse(
            c._ev_overrides_charge_grid(sensor_mod.MODE_CHARGE_GRID, hour, {other_hour}, ev_max_charge_kw=1.5)
        )

    def test_not_overridden_when_kw_zero(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        self.assertFalse(
            c._ev_overrides_charge_grid(sensor_mod.MODE_CHARGE_GRID, hour, {hour}, ev_max_charge_kw=0.0)
        )

    def test_not_overridden_for_other_modes(self):
        c = _make_coordinator(FakeHass())
        hour = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        self.assertFalse(
            c._ev_overrides_charge_grid(sensor_mod.MODE_SELF_CONSUME, hour, {hour}, ev_max_charge_kw=1.5)
        )


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestEvChargingExcludedFromSelfConsume(unittest.TestCase):
    """Integratietest via handle_p1_update: met een geconfigureerde EV-sensor
    trekt de batterij niet leeg om de auto te laden."""

    def test_battery_ignores_ev_share_of_import(self):
        import asyncio

        config = _base_config()
        config["ev_charging_power_sensor"] = "sensor.ev_power"
        hass = FakeHass()
        hass.states.set("sensor.l1_import", "2.0")  # 2000W, grotendeels de auto
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        hass.states.set("sensor.ev_power", "1.8")  # 1800W daarvan is de auto
        c = _make_coordinator(hass, config)
        c.data["mode"] = sensor_mod.MODE_SELF_CONSUME_ONLY
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        # Alleen het overige huisverbruik (~200W), niet de volle 2000W.
        self.assertLess(c.data["p1"], 0.0)
        self.assertGreater(c.data["p1"], -400.0)

    def test_without_ev_sensor_full_import_is_covered(self):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "2.0")
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)  # geen ev_charging_power_sensor
        c.data["mode"] = sensor_mod.MODE_SELF_CONSUME_ONLY
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertLessEqual(c.data["p1"], -1500.0)


@unittest.skipUnless(HAS_HA, "homeassistant package not installed in this environment")
class TestBatteryHeater(unittest.TestCase):
    def test_heater_warms_battery_and_draws_from_battery_not_grid(self):
        import asyncio

        hass = FakeHass()
        for i in (1, 2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        c.data["mode"] = sensor_mod.MODE_HOLD
        # Koude batterij ver onder het instelpunt (5.0) -> verwarming moet aanslaan.
        c.data["t_bat"] = -5.0
        c._t_bat_internal = -5.0
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertTrue(c.data["batterij_verwarming_actief"])
        self.assertGreater(c.data["t_bat"], -5.0)  # zichtbaar opgewarmd
        self.assertLess(c.data["p1"], 0.0)  # zichtbaar ontladen, niet "uit het niets"
        self.assertEqual(c.data["p_net_real"], 0.0)  # niet óók als extra netimport geboekt

    def test_heater_draw_does_not_leak_into_net_simulation_as_export(self):
        import asyncio

        hass = FakeHass()
        hass.states.set("sensor.l1_import", "0.15")  # 150W huisverbruik op fase 1
        hass.states.set("sensor.l1_export", "0")
        for i in (2, 3):
            hass.states.set(f"sensor.l{i}_import", "0")
            hass.states.set(f"sensor.l{i}_export", "0")
        c = _make_coordinator(hass)
        c.data["mode"] = sensor_mod.MODE_SELF_CONSUME_ONLY
        # Koude batterij -> verwarming slaat aan bovenop het eigenverbruik.
        c.data["t_bat"] = -5.0
        c._t_bat_internal = -5.0
        c._last_run = datetime.now() - timedelta(seconds=10)

        asyncio.run(c.handle_p1_update())

        self.assertTrue(c.data["batterij_verwarming_actief"])
        # p1 ontlaadt voor het huis (150W) én de verwarming (100W) -- zichtbaar
        # meer dan het huis alleen nodig heeft.
        self.assertLess(c.data["p1"], -150.0)
        # Maar de net-simulatie mag daardoor geen export tonen: de verwarming
        # put uit de cellen, niet van het net af.
        self.assertGreaterEqual(c.data["sim_p1"], -1e-6)
        self.assertGreaterEqual(c.data["sim_p_total"], -1e-6)


if __name__ == "__main__":
    unittest.main()
