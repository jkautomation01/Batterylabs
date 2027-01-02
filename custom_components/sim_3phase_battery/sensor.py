import asyncio
import logging
import json
import os
import math
import bisect
import time
from datetime import datetime, timedelta, timezone

from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
from homeassistant.helpers import entity_registry as er
from homeassistant.components.sensor import SensorEntity, SensorStateClass, SensorDeviceClass
from homeassistant.helpers.entity import EntityCategory
from homeassistant.const import (
    PERCENTAGE, UnitOfPower, UnitOfTemperature,
    CURRENCY_EURO, UnitOfElectricPotential, UnitOfElectricCurrent,
    UnitOfEnergy,
)

from .const import (
    DOMAIN, SAVE_INTERVAL_S, PROFILE_SAVE_INTERVAL_S,
    PROFILE_SLOTS_TOTAL, PROFILE_EMA_ALPHA,
    PROFILE_THRESHOLD_ACTIVE, PROFILE_THRESHOLD_RELIABLE, PROFILE_DAYS_CAP,
    PROFILE_WEEKS_ACTIVE, PROFILE_WEEKS_RELIABLE,
    ZONNEPLAN_PRICE_DIVISOR,
    PRICE_NEGATIVE_THRESHOLD,
    SOLAR_GAUSS_PEAK_HOUR, SOLAR_GAUSS_SIGMA,
    PRICE_SPREAD_MIN_EUR, PRICE_SPREAD_MAX_EUR, PRICE_SPREAD_MAX_DEPTH_PCT,
    FEED_IN_MODE_FIXED, FEED_IN_MODE_SENSOR, FEED_IN_MODE_ZONNEBONUS, FEED_IN_TARIFF_DEFAULT_EUR,
    ZONNEBONUS_SURCHARGE_EUR, ZONNEBONUS_PCT, MARKET_PRICE_MARKUP_DEFAULT_EUR, VAT_PCT_DEFAULT,
    DC_VOLTAGE_MIN, POWER_ACTIVE_THRESHOLD_W, SOLAR_SURPLUS_PHASE_THRESHOLD_W, INV_THERMAL_RESISTANCE,
    CHARGE_RAMP_W_PER_S, DP_RESERVE_FLOOR_SOC_DEFAULT, UPDATE_GAP_WARNING_THRESHOLD_S,
    BATTERY_HEATER_POWER_W, BATTERY_HEATER_SETPOINT_C, BATTERY_HEATER_HYSTERESIS_C,
    BATTERY_HEATER_THERMAL_GAIN_C_PER_W,
    FUSE_AMPERE_DEFAULT, FUSE_SAFETY_PCT_DEFAULT, GRID_VOLTAGE_V,
    SOH_WARNING_THRESHOLD, TEMP_BAT_WARNING_HIGH, TEMP_BAT_CAUTION_LOW,
    MODE_AUTO, MODE_FORCE_CHARGE, MODE_SELF_CONSUME_ONLY, MODE_DISCHARGE_ONLY, MODE_HOLD, ALL_MODES,
    SELF_CONSUME_RESERVE_MARGIN_PCT, SELL_RESERVE_MIN_SOC_MARGIN_PCT,
    PROFILE_STATUS_LEARNING, PROFILE_STATUS_ACTIVE_LIMITED, PROFILE_STATUS_ACTIVE_RELIABLE,
)
from .hardware_profiles import PYLONTECH_PROFILES, VICTRON_PROFILES
from . import dp_optimizer
from .dp_optimizer import MODE_IDLE, MODE_CHARGE_GRID, MODE_DISCHARGE_SELL, MODE_SELF_CONSUME
from . import forecast_learning

_LOGGER = logging.getLogger(__name__)


# Begrenst het aantal DP-stappen ongeacht de brondata-resolutie of -horizon.
# 144 stappen = 36u bij kwartierdata: genoeg voor alles wat Zonneplan bekend
# maakt (na 13:00 tot en met morgen middernacht, hooguit 35 uur), en nog steeds
# een begrensde rekentijd.
MAX_DP_PLAN_STEPS = 144


def _detect_step_hours(forecast: list) -> float:
    """Leidt de tijdstap (in klokuren) van een prijs-forecast af uit het
    verschil tussen de eerste twee entries. 1.0 voor uurprijzen, 0.25 voor
    kwartierprijzen. Valt terug op 1.0 (backwards compatible) als er te
    weinig data is of de forecast geen bruikbare timestamps heeft."""
    if not forecast or len(forecast) < 2:
        return 1.0
    try:
        delta = (forecast[1]["hour"] - forecast[0]["hour"]).total_seconds() / 3600.0
    except (KeyError, TypeError):
        return 1.0
    return delta if delta > 0 else 1.0


async def async_setup_entry(hass, config_entry, async_add_entities):
    coordinator = hass.data[DOMAIN][config_entry.entry_id]

    # Basisset: de sensoren/controls die een echt commercieel batterij-/omvormer-
    # systeem (Tesla Powerwall, Sigenergy, AlphaESS-stijl app) ook zou tonen.
    # Score-/advies-engine en forecast-leren hebben geen eigen entiteiten; die
    # berekeningen lopen in de coordinator gewoon door. Sensoren die de dashboard-
    # kaarten (batterylabs-plan-card, -timeline-card, -battery-card) rechtstreeks
    # uitlezen bestaan met enabled=False (verborgen, niet verwijderd).
    # Sinds 5.1.0 zijn de per-fase en DC-bus waarden weer als entiteit ontsloten
    # voor de energy-topology-card: Netto P1 L1-L3 (Sim), DC Spanning, DC Stroom,
    # Inverter L1-L3 Temperatuur en Inverter L1-L3 Status.
    sensors = [
        BatterySensor(coordinator, "SoC", "soc", PERCENTAGE, SensorDeviceClass.BATTERY),
        BatterySensor(coordinator, "Batterij Vermogen Totaal", "p_total", UnitOfPower.WATT, SensorDeviceClass.POWER),
        BatterySensor(coordinator, "Netto P1 Totaal (Sim)", "sim_p_total", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L1 Vermogen", "p1", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L2 Vermogen", "p2", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L3 Vermogen", "p3", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "State of Health", "soh", PERCENTAGE, None),
        BatterySensor(coordinator, "Batterij Temperatuur", "t_bat", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter Temperatuur", "t_inv_avg", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, entity_category=EntityCategory.DIAGNOSTIC),
        BatteryTextSensor(coordinator, "Tijd tot Leeg", "time_to_empty", "mdi:battery-clock"),
        BatteryTextSensor(coordinator, "Tijd tot Vol", "time_to_full", "mdi:battery-arrow-up-clock"),
        BatterySensor(coordinator, "Besparing Totaal", "savings", CURRENCY_EURO, SensorDeviceClass.MONETARY),
        BatterySensor(coordinator, "ROI Percentage", "roi_perc", PERCENTAGE, None),
        BatteryStatusSensor(coordinator),
        BatterySensor(coordinator, "Batterij Geladen Totaal", "energy_in", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        BatterySensor(coordinator, "Batterij Ontladen Totaal", "energy_out", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        BatteryTextSensor(coordinator, "Actie Nu", "actie_uitleg", "mdi:information", enabled=False),
        BatteryTextSensor(coordinator, "Actie Reden", "actie_reden", "mdi:text-box", enabled=False),
        BatteryTextSensor(coordinator, "Plan Actie Huidig Uur", "plan_action", "mdi:lightning-bolt", enabled=False),
        BatterySensor(coordinator, "Plan SoC Doel", "plan_soc_target", PERCENTAGE, None, enabled=False),
        BatteryTextSensor(coordinator, "Volgende Actie", "plan_next_action", "mdi:lightning-bolt-outline", enabled=False),
        BatteryTextSensor(coordinator, "Laad- en Verkoopvensters", "laad_verkoop_vensters", "mdi:clock-outline"),
        BatterySensor(coordinator, "Verwachte Besparing 24h", "plan_savings_24h", CURRENCY_EURO, SensorDeviceClass.MONETARY, enabled=False),
        BatterySensor(coordinator, "PV Verwacht Vandaag", "pv_forecast_today_kwh", UnitOfEnergy.KILO_WATT_HOUR, None, enabled=False),
        BatterySensor(coordinator, "Restcapaciteit", "restcapaciteit_kwh", UnitOfEnergy.KILO_WATT_HOUR, None, enabled=False),
        BatterySensor(coordinator, "Huisreserve SoC", "_house_reserve_soc", PERCENTAGE, None, enabled=False),
        BatteryTextSensor(coordinator, "Batterijverwarming Actief", "batterij_verwarming_actief", "mdi:radiator", enabled=False),
        BatterySensor(coordinator, "Batterijverwarming Vermogen", "batterij_verwarming_vermogen_w", UnitOfPower.WATT, SensorDeviceClass.POWER, enabled=False),
        BatterySensor(coordinator, "Batterijverwarming Energie", "batterij_verwarming_energie_kwh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, enabled=False),
        BatteryTextSensor(coordinator, "Verkoop Actief", "verkoop_actief", "mdi:cash-multiple", enabled=False),
        BatterySensor(coordinator, "Besparing Vandaag", "savings_today_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY),
        BatterySensor(coordinator, "Besparing Deze Maand", "savings_month_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY),
        BatterySensor(coordinator, "Besparing Zelfverbruik", "savings_self_consumption_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY, enabled=False),
        BatterySensor(coordinator, "Opbrengst Verkoop/Export", "savings_export_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY, enabled=False),
        BatterySensor(coordinator, "Kosten Netladen", "cost_grid_charge_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY, enabled=False),
        BatterySensor(coordinator, "Kosten Batterijverwarming", "cost_heater_eur", CURRENCY_EURO, SensorDeviceClass.MONETARY, enabled=False),
        BatterySensor(coordinator, "Energie Geladen Zon", "energy_charged_solar_kwh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, enabled=False),
        BatterySensor(coordinator, "Energie Geladen Net", "energy_charged_grid_kwh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, enabled=False),
        BatterySensor(coordinator, "Energie Ontladen Zelfverbruik", "energy_discharged_self_kwh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, enabled=False),
        BatterySensor(coordinator, "Energie Ontladen Verkocht", "energy_discharged_sold_kwh", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, enabled=False),
        # Per-fase en DC-bus waarden (energy-topology-card), sinds 5.1.0.
        # Technisch/installateursdetail -> diagnostic, net als bij een
        # commercieel systeem (per-string/per-fase data zit onder "Details",
        # niet op het hoofdscherm).
        BatterySensor(coordinator, "Netto P1 L1 (Sim)", "sim_p1", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Netto P1 L2 (Sim)", "sim_p2", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Netto P1 L3 (Sim)", "sim_p3", UnitOfPower.WATT, SensorDeviceClass.POWER, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "DC Spanning", "v_dc", UnitOfElectricPotential.VOLT, SensorDeviceClass.VOLTAGE, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "DC Stroom", "i_dc", UnitOfElectricCurrent.AMPERE, SensorDeviceClass.CURRENT, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L1 Temperatuur", "t_inv1", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L2 Temperatuur", "t_inv2", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, entity_category=EntityCategory.DIAGNOSTIC),
        BatterySensor(coordinator, "Inverter L3 Temperatuur", "t_inv3", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, entity_category=EntityCategory.DIAGNOSTIC),
        BatteryInverterStatusSensor(coordinator, "L1", "inv_l1_stat", entity_category=EntityCategory.DIAGNOSTIC),
        BatteryInverterStatusSensor(coordinator, "L2", "inv_l2_stat", entity_category=EntityCategory.DIAGNOSTIC),
        BatteryInverterStatusSensor(coordinator, "L3", "inv_l3_stat", entity_category=EntityCategory.DIAGNOSTIC),
    ]

    async_add_entities(sensors)


class BatteryCoordinator:
    def __init__(self, hass, config, entry_id):
        self.hass = hass
        self._config = config
        self._entry_id = entry_id
        self._state_file = hass.config.path(f"sim_battery_{entry_id}.json")
        self._profile_file = hass.config.path(f"sim_battery_{entry_id}_profile.json")
        self._cancel_p1 = None
        self._cancel_slow = None
        self._cancel_timer = None
        self._unsub_event = None
        self._last_save = datetime.now()
        self._last_profile_save = datetime.now()
        self._last_run = datetime.now()
        self._last_slow_run = datetime.now()
        self._last_plan_hour = -1
        self._last_forecast_record_hour = -1
        self._hour_acc = ("", 0.0, 0.0, 0)  # uur, som verbruik (W), som zon (W), aantal metingen

        bat_model = config.get("battery_model", "US5000")
        inv_model = config.get("inverter_model", "MultiPlus-II 48/5000")
        self._bat_profile = PYLONTECH_PROFILES.get(bat_model, PYLONTECH_PROFILES["US5000"])
        self._inv_profile = VICTRON_PROFILES.get(inv_model, VICTRON_PROFILES["MultiPlus-II 48/5000"])
        self._modules = int(config.get("battery_modules", 1))

        self._cap_kwh = self._bat_profile.capacity_kwh * self._modules
        self._cap_wh = self._cap_kwh * 1000
        self._usable_kwh = self._bat_profile.usable_kwh * self._modules

        self._config["cap_kwh"] = self._cap_kwh
        self._config["inv_kw_per_phase"] = self._inv_profile.power_cont_25c_w / 1000.0
        self._config["ev_reserve_soc"] = float(
            config.get("ev_min_soc", config.get("ev_reserve_soc", 30.0))
        )

        self._profile = [[0.0] * 24 for _ in range(7)]
        self._profile_days: list[list[set]] = [[set() for _ in range(24)] for _ in range(7)]

        self._plan: dict = {}
        self._plan_step_hours: float = 1.0
        self._plan_keys_sorted: list = []
        self._dp_building: bool = False
        self._ps_active: bool = False
        self._soc_full_hold: bool = False
        self._charge_ramp_w: list = [0.0, 0.0, 0.0]
        self._discharge_ramp_w: list = [0.0, 0.0, 0.0]
        self._sell_active: bool = False
        self._charge_hours_needed: int | None = None
        self._sell_hours_available: int | None = None
        self._t_bat_internal: float = 20.0
        self._t_inv_internal: list = [25.0, 25.0, 25.0]
        self._pv_forecast_cache: dict = {}
        self._pv_forecast_fetched_at: datetime = datetime.min

        self.data = {
            "soc": 50.0, "soh": 100.0, "savings": 0.0,
            "energy_in": 0.0, "energy_out": 0.0, "cycles": 0.0,
            "p_total": 0.0, "p1": 0.0, "p2": 0.0, "p3": 0.0, "p_net_real": 0.0,
            "i_dc": 0.0, "v_dc": 52.4,
            "sim_p_total": 0.0, "sim_p1": 0.0, "sim_p2": 0.0, "sim_p3": 0.0,
            "autarky": 0.0, "self_consumption": 0.0,
            "roi_perc": 0.0, "rte": 100.0, "health_msg": "Healthy",
            "solar_to_bat": 0.0, "solar_to_grid": 0.0,
            "time_to_empty": "N.v.t.", "time_to_full": "N.v.t.",
            "t_bat": 20.0, "t_inv1": 25.0, "t_inv2": 25.0, "t_inv3": 25.0, "t_inv_avg": 25.0,
            "status": "Standby",
            "inv_l1_stat": "Standby", "inv_l2_stat": "Standby", "inv_l3_stat": "Standby",
            "mode": MODE_AUTO,
            "plan_action": "N.v.t.", "plan_soc_target": 50.0,
            "plan_next_action": "N.v.t.", "plan_savings_24h": 0.0,
            "pv_forecast_today_kwh": 0.0, "soh_degradation_rate": 0.0,
            "profile_pct": 0.0, "profile_status": PROFILE_STATUS_LEARNING,
            "profile_days_to_next": PROFILE_WEEKS_ACTIVE * 7,
            "profile_slots_filled": 0, "profile_last_reset": "Nooit",
            "_plan_full": {},
            "_price_now": 0.0,
            "_price_forecast": [],
            "_pv_hourly": [],
            # Was ooit de losse peak-shaving-vloer; die dispatchtak is vervallen,
            # maar de vloer-rol voor de DP-/greedy-planner bleef nodig (zie
            # DP_RESERVE_FLOOR_SOC_DEFAULT in const.py).
            "dp_reserve_floor_soc": DP_RESERVE_FLOOR_SOC_DEFAULT,
            "peak_shaving_actief": False,
            "_last_update_gap_s": 0.0,
            "_update_gaps_count": 0,
            "batterij_verwarming_actief": False,
            "batterij_verwarming_vermogen_w": 0.0,
            "batterij_verwarming_energie_kwh": 0.0,
            "savings_self_consumption_eur": 0.0,
            "savings_export_eur": 0.0,
            "cost_grid_charge_eur": 0.0,
            "cost_heater_eur": 0.0,
            "energy_charged_solar_kwh": 0.0,
            "energy_charged_grid_kwh": 0.0,
            "energy_discharged_self_kwh": 0.0,
            "energy_discharged_sold_kwh": 0.0,
            "savings_today_eur": 0.0,
            "savings_month_eur": 0.0,
            "_savings_rollup_day": "",
            "_savings_rollup_month": "",
            "verkoop_actief": False,
            "laad_verkoop_vensters": "Geen vensters gepland",
            "_house_reserve_soc": 0.0,
            "_arbitrage_depth_pct": 0.0,
            "dp_expected_cost_eur": 0.0,
            "day_spread_eur": 0.0,
            "arbitrage_actief": False,
            "actie_uitleg": "Opstarten...",
            "actie_reden": "",
            "restcapaciteit_kwh": 0.0,
            "_advisor_days": 0.0,
            "forecast_leren_samenvatting": "Nog aan het leren -- onvoldoende vergelijkingen tussen voorspelling en realiteit.",
            "forecast_leren_pv_nauwkeurigheid": 0.0, "forecast_leren_verbruik_nauwkeurigheid": 0.0,
            "verbruik_forecast_w": [],
            "install_date": datetime.now().strftime("%Y-%m-%d"),
        }

        self._unsub_event = hass.bus.async_listen(
            "sim_battery_mode_changed", self._handle_mode_change
        )
        self._forecast_learning = forecast_learning.ForecastLearningState()
        self._listeners: list = []

    def set_cancel_timer(self, cancel_p1, cancel_slow=None):
        self._cancel_p1 = cancel_p1
        self._cancel_slow = cancel_slow

    def cancel(self):
        if self._cancel_p1:
            self._cancel_p1()
            self._cancel_p1 = None
        if self._cancel_slow:
            self._cancel_slow()
            self._cancel_slow = None
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        if self._unsub_event:
            self._unsub_event()
            self._unsub_event = None

    def register_listener(self, callback):
        self._listeners.append(callback)

    def _handle_mode_change(self, event):
        self.data["mode"] = event.data.get("mode")

    async def async_load_data(self):
        def _read():
            if not os.path.exists(self._state_file):
                return None
            try:
                with open(self._state_file, "r") as f:
                    return json.load(f)
            except Exception as exc:
                _LOGGER.warning("BatteryLabs: state lezen mislukt: %s", exc)
                return None

        loaded = await self.hass.async_add_executor_job(_read)
        if loaded:
            # Migratie: "savings" kwam uit een oudere, eenzijdige formule (nooit
            # netladen-kosten aftrekken, export tegen de verkeerde prijs). Die
            # historische waarde is niet vergelijkbaar met de nieuwe nettoformule
            # (zie handle_p1_update) en wordt daarom eenmalig teruggezet zodra een
            # bestand van vóór deze wijziging wordt geladen.
            if "cost_grid_charge_eur" not in loaded:
                loaded["savings"] = 0.0
            self.data.update({k: v for k, v in loaded.items() if k in self.data})
            # Migratie: "peak_shaving_min_soc" heette tot deze refactor zo --
            # de losse peak-shaving-dispatch is vervallen, maar de vloer-rol
            # bleef nodig onder de nieuwe naam dp_reserve_floor_soc.
            if "dp_reserve_floor_soc" not in loaded and "peak_shaving_min_soc" in loaded:
                self.data["dp_reserve_floor_soc"] = loaded["peak_shaving_min_soc"]

        if self.data.get("mode") not in ALL_MODES:
            self.data["mode"] = MODE_AUTO

    async def _async_save_data(self):
        snapshot = {k: self.data[k] for k in (
            "soc", "soh", "savings", "energy_in", "energy_out",
            "t_bat", "roi_perc", "cycles", "mode", "install_date",
            "dp_reserve_floor_soc",
            "batterij_verwarming_energie_kwh",
            "savings_self_consumption_eur", "savings_export_eur",
            "cost_grid_charge_eur", "cost_heater_eur",
            "energy_charged_solar_kwh", "energy_charged_grid_kwh",
            "energy_discharged_self_kwh", "energy_discharged_sold_kwh",
            "savings_today_eur", "savings_month_eur",
            "_savings_rollup_day", "_savings_rollup_month",
        )}

        def _write():
            try:
                with open(self._state_file, "w") as f:
                    json.dump(snapshot, f)
            except Exception as exc:
                _LOGGER.warning("BatteryLabs: state schrijven mislukt: %s", exc)

        await self.hass.async_add_executor_job(_write)

    async def async_save_state(self):
        await self._async_save_data()

    async def async_load_profile(self):
        def _read():
            if not os.path.exists(self._profile_file):
                return None
            try:
                with open(self._profile_file, "r") as f:
                    return json.load(f)
            except Exception as exc:
                _LOGGER.warning("BatteryLabs: profiel lezen mislukt: %s", exc)
                return None

        loaded = await self.hass.async_add_executor_job(_read)
        if loaded:
            if "profile" in loaded:
                self._profile = loaded["profile"]
            if "profile_days" in loaded:
                self._profile_days = [
                    [set(day_set) for day_set in week_row]
                    for week_row in loaded["profile_days"]
                ]
            if "last_reset" in loaded:
                self.data["profile_last_reset"] = loaded["last_reset"]
            if "forecast_learning" in loaded:
                self._forecast_learning.from_dict(loaded["forecast_learning"])

    async def _async_save_profile(self):
        profile_days_serializable = [
            [list(day_set) for day_set in week_row]
            for week_row in self._profile_days
        ]
        snapshot = {
            "profile": self._profile,
            "profile_days": profile_days_serializable,
            "last_reset": self.data["profile_last_reset"],
            "forecast_learning": self._forecast_learning.to_dict(),
        }

        def _write():
            try:
                with open(self._profile_file, "w") as f:
                    json.dump(snapshot, f)
            except Exception as exc:
                _LOGGER.warning("BatteryLabs: profiel schrijven mislukt: %s", exc)

        await self.hass.async_add_executor_job(_write)

    async def async_reset_profile(self):
        self._profile = [[0.0] * 24 for _ in range(7)]
        self._profile_days = [[set() for _ in range(24)] for _ in range(7)]
        self._set_plan({})
        self.data["laad_verkoop_vensters"] = "Geen vensters gepland"
        self.data["profile_last_reset"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.data["profile_pct"] = 0.0
        self.data["profile_status"] = PROFILE_STATUS_LEARNING
        self.data["plan_action"] = "N.v.t."
        self.data["plan_soc_target"] = self.data["soc"]

        def _delete():
            try:
                if os.path.exists(self._profile_file):
                    os.remove(self._profile_file)
            except Exception as exc:
                _LOGGER.warning("BatteryLabs: profiel verwijderen mislukt: %s", exc)

        await self.hass.async_add_executor_job(_delete)
        _LOGGER.info("BatteryLabs: leerprofiel gereset op %s", self.data["profile_last_reset"])

    def _format_time(self, hours_decimal):
        if hours_decimal <= 0 or hours_decimal > 240:
            return "N.v.t."
        total_min = int(hours_decimal * 60)
        return f"{total_min // 60}u {total_min % 60}m"

    def _safe_state(self, entity_id: str, fallback: float = 0.0) -> float:
        if not entity_id:
            return fallback
        state_obj = self.hass.states.get(entity_id)
        if state_obj is None:
            _LOGGER.debug("BatteryLabs: entiteit '%s' niet gevonden", entity_id)
            return fallback
        val = state_obj.state
        if val in (None, "unknown", "unavailable", "none"):
            return fallback
        try:
            return float(str(val).replace(",", "."))
        except (ValueError, TypeError):
            _LOGGER.warning("BatteryLabs: '%s' niet naar float: %s", entity_id, val)
            return fallback

    def _safe_attribute(self, entity_id: str, attribute: str, fallback=None):
        if not entity_id:
            return fallback
        state_obj = self.hass.states.get(entity_id)
        if state_obj is None:
            return fallback
        return state_obj.attributes.get(attribute, fallback)

    def _get_feed_in_price(self) -> float:
        """Terugleveringstarief: vast getal, via een gekoppelde sensor, of de
        Zonneplan Zonnebonus-formule."""
        mode = self._config.get("feed_in_mode", FEED_IN_MODE_FIXED)
        if mode == FEED_IN_MODE_ZONNEBONUS:
            return self._estimate_zonnebonus_price()
        if mode == FEED_IN_MODE_SENSOR:
            sensor_id = self._config.get("feed_in_tariff_sensor", "")
            if sensor_id:
                return self._safe_state(sensor_id, fallback=float(self._config.get("feed_in_tariff_eur", FEED_IN_TARIFF_DEFAULT_EUR)))
        return float(self._config.get("feed_in_tariff_eur", FEED_IN_TARIFF_DEFAULT_EUR))

    def _estimate_zonnebonus_price(self) -> float:
        """Zonneplan Zonnebonus: 10% opslag op (kale marktprijs + €0,02/kWh
        inkoopvergoeding), alleen tussen zonsopkomst en zonsondergang en
        alleen als dat positief is -- anders (of buiten daglicht) alleen de
        kale marktprijs + inkoopvergoeding, met een bodem van €0 (geen
        terugleverkosten). De kale marktprijs is niet los beschikbaar in de
        Zonneplan/ANWB-sensoren -- die geven alleen de all-in koopprijs --
        en wordt dus afgeleid door btw, energiebelasting en inkoopkosten
        (afname) eraf te halen."""
        zonneplan_id = self._config.get("zonneplan_sensor", "")
        all_in_price = self._safe_state(zonneplan_id, fallback=0.0)
        if all_in_price > 10.0:
            all_in_price = all_in_price / ZONNEPLAN_PRICE_DIVISOR
        vat_pct = float(self._config.get("vat_pct", VAT_PCT_DEFAULT))
        markup = float(self._config.get("market_price_markup_eur", MARKET_PRICE_MARKUP_DEFAULT_EUR))
        market_price = (all_in_price / (1 + vat_pct / 100)) - markup

        base = market_price + ZONNEBONUS_SURCHARGE_EUR
        if base <= 0:
            return 0.0

        sun_state = self.hass.states.get("sun.sun")
        daylight = sun_state is not None and sun_state.state == "above_horizon"
        if daylight:
            return base * (1 + ZONNEBONUS_PCT / 100)
        return base

    def _update_profile_progress(self):
        total_slots = 7 * 24
        days_per_slot = [
            len(self._profile_days[d][h])
            for d in range(7)
            for h in range(24)
        ]

        slots_filled = sum(1 for d in days_per_slot if d >= 1)
        self.data["profile_slots_filled"] = slots_filled

        phase1_progress = sum(
            min(d / PROFILE_THRESHOLD_ACTIVE, 1.0) for d in days_per_slot
        ) / total_slots

        phase2_progress = sum(
            min(d / PROFILE_THRESHOLD_RELIABLE, 1.0) for d in days_per_slot
        ) / total_slots

        pct_total = (phase1_progress * 50.0) + (phase2_progress * 50.0)
        self.data["profile_pct"] = round(pct_total, 1)

        if pct_total >= 100.0:
            self.data["profile_status"] = PROFILE_STATUS_ACTIVE_RELIABLE
            self.data["profile_days_to_next"] = 0
        elif phase1_progress >= 1.0:
            self.data["profile_status"] = PROFILE_STATUS_ACTIVE_LIMITED
            avg_days = sum(days_per_slot) / total_slots
            days_remaining = max(0.0, PROFILE_THRESHOLD_RELIABLE - avg_days)
            self.data["profile_days_to_next"] = max(0, round(days_remaining))
        else:
            self.data["profile_status"] = PROFILE_STATUS_LEARNING
            avg_days = sum(days_per_slot) / total_slots
            days_remaining = max(0.0, PROFILE_THRESHOLD_ACTIVE - avg_days)
            self.data["profile_days_to_next"] = max(0, round(days_remaining))

    def _parse_price_forecast(self) -> list:
        sensor_id = self._config.get("zonneplan_sensor", "")
        raw = self._safe_attribute(sensor_id, "forecast", fallback=None)
        if not raw or not isinstance(raw, list):
            return []

        result = []
        for entry in raw:
            try:
                price_raw = entry.get("electricity_price") or (entry.get("price_tax_included") or {}).get("amount", 0)
                price_eur = price_raw / ZONNEPLAN_PRICE_DIVISOR
                dt_raw = entry.get("datetime") or entry.get("start_date", "")
                if isinstance(dt_raw, datetime):
                    dt = dt_raw if dt_raw.tzinfo else dt_raw.replace(tzinfo=timezone.utc)
                else:
                    dt = datetime.fromisoformat(str(dt_raw).replace("Z", "+00:00"))
                result.append({
                    "hour": dt,
                    "price_eur": price_eur,
                    "tariff": entry.get("tariff_group", "normal"),
                    "sustainability": entry.get("sustainability_score") if isinstance(entry.get("sustainability_score"), (int, float)) else (entry.get("sustainability_score") or {}).get("permille", 0),
                    "negative": price_eur < PRICE_NEGATIVE_THRESHOLD,
                    "feed_in_eur": entry.get("return_price"),
                })
            except Exception as exc:
                _LOGGER.debug("BatteryLabs: prijsentry overgeslagen: %s", exc)

        result.sort(key=lambda x: x["hour"])
        # Voorbije stappen eruit: de prijslijst begint een dag terug, en met de
        # grens van MAX_DP_PLAN_STEPS zou het plan anders eindigen voor nu.
        step = timedelta(hours=_detect_step_hours(result))
        now = datetime.now(timezone.utc)
        return [e for e in result if e["hour"] + step > now]

    def _plan_blocks(self) -> list:
        """Aaneengesloten laad- en ontlaadblokken uit het plan met echte tijden,
        voor grafieken. Ontladen is zowel verkopen als het eigen huis voeden."""
        step = timedelta(hours=self._plan_step_hours or 1.0)
        kinds = {MODE_CHARGE_GRID: "laden", MODE_DISCHARGE_SELL: "ontladen", MODE_SELF_CONSUME: "ontladen"}
        blocks = []
        for ts in self._plan_keys_sorted:
            kind = kinds.get(self._plan[ts].get("target_mode"))
            if not kind:
                continue
            if blocks and blocks[-1][2] == kind and blocks[-1][1] == ts:
                blocks[-1][1] = ts + step
            else:
                blocks.append([ts, ts + step, kind])
        return [{"van": a.isoformat(), "tot": b.isoformat(), "soort": k} for a, b, k in blocks]

    def _plan_hours(self) -> list:
        """Het hele plan per uur, voor een staafgrafiek: SoC aan het eind van het
        uur, geladen en geleverde kWh en de gemiddelde inkoopprijs."""
        hours = {}
        for ts in self._plan_keys_sorted:
            p = self._plan[ts]
            h = hours.setdefault(ts.replace(minute=0, second=0, microsecond=0), [0.0, 0.0, 0.0, []])
            h[0] = p.get("target_soc", 0.0)
            h[1] += max(0.0, p.get("action_kwh", 0.0))
            h[2] += max(0.0, -p.get("action_kwh", 0.0))
            h[3].append(p.get("price_eur", 0.0))
        return [
            {"uur": ts.isoformat(), "soc": round(soc, 1), "laadt": round(up, 2),
             "levert": round(down, 2), "prijs": round(sum(prices) / len(prices), 4)}
            for ts, (soc, up, down, prices) in hours.items()
        ]

    def _windows_from_plan(self) -> str:
        """Leidt laad_verkoop_vensters rechtstreeks af uit het DP-plan (self._plan):
        groepeert stappen met target_mode CHARGE_GRID/DISCHARGE_SELL. Dit is de
        enige plek die de vensters bouwt -- geen los blok-zoekalgoritme meer."""
        if not self._plan_keys_sorted:
            return "Geen vensters gepland"
        charge_hours = {
            ts for ts in self._plan_keys_sorted
            if self._plan.get(ts, {}).get("target_mode") == MODE_CHARGE_GRID
        }
        sell_hours = {
            ts for ts in self._plan_keys_sorted
            if self._plan.get(ts, {}).get("target_mode") == MODE_DISCHARGE_SELL
        }
        step = timedelta(hours=self._plan_step_hours or 1.0)
        return self._format_windows(charge_hours, sell_hours, step)

    def _format_windows(self, charge_hours: set, sell_hours: set, step: timedelta) -> str:
        """Tesla-smart-charging-stijl samenvatting van de geplande laad- en
        verkoopvensters: per dag gegroepeerd, aaneengesloten stappen samengevoegd.
        'step' is de resolutie van de prijsdata (kwartier of uur) -- zonder dit
        zouden aaneengesloten kwartieren niet worden samengevoegd tot één venster."""
        if not charge_hours and not sell_hours:
            return "Geen vensters gepland"

        entries = sorted(
            [(ts, "charge") for ts in charge_hours] + [(ts, "sell") for ts in sell_hours],
            key=lambda x: x[0]
        )

        # Eerste doorgang: bouw aaneengesloten reeksen, met speling van 1 stap
        # tussen twee stukken van dezelfde strategie -- voorkomt versnippering
        # door een losse tussenliggende stap (bv. IDLE rond een SoC-afronding
        # of een resolutiewissel in de DP-horizon) die anders twee vensters
        # van dezelfde strategie uit elkaar zou trekken.
        ranges = []
        for ts, kind in entries:
            local = ts.astimezone()
            if ranges and ranges[-1][2] == kind and local - ranges[-1][1] <= step * 2:
                ranges[-1] = (ranges[-1][0], local, kind)
            else:
                ranges.append((local, local, kind))

        # Tweede doorgang: een venster van precies 1 stap, geïsoleerd tussen
        # twee andere/andersoortige vensters, is ruis -- laat het vallen i.p.v.
        # het als eigen flikkerend venster te tonen.
        cleaned = []
        for idx, (start, end, kind) in enumerate(ranges):
            is_single_step = (end - start) < step
            prev_kind = ranges[idx - 1][2] if idx > 0 else None
            next_kind = ranges[idx + 1][2] if idx + 1 < len(ranges) else None
            isolated = (
                is_single_step and prev_kind is not None and next_kind is not None
                and prev_kind != kind and next_kind != kind
            )
            if not isolated:
                cleaned.append((start, end, kind))
        ranges = cleaned
        if not ranges:
            return "Geen vensters gepland"

        today = datetime.now().astimezone().date()
        tomorrow = today + timedelta(days=1)
        by_day: dict = {}
        for start, end, kind in ranges:
            icon = "⚡" if kind == "charge" else "💶"
            txt = (f"{icon} {start.strftime('%H:%M')}" if start == end
                   else f"{icon} {start.strftime('%H:%M')}-{end.strftime('%H:%M')}")
            by_day.setdefault(start.date(), []).append((start, txt))

        parts = []
        for day in sorted(by_day.keys()):
            label = "Vandaag" if day == today else "Morgen" if day == tomorrow else day.strftime("%d %b")
            items = [txt for _, txt in sorted(by_day[day], key=lambda x: x[0])]
            parts.append(f"{label}: " + ", ".join(items))

        return " | ".join(parts)

    def _get_pv_hourly_forecast(self) -> list:
        if not self._config.get("pv_present", False):
            return [0.0] * 24

        cached = self._pv_forecast_cache.get("hourly_wh") if self._pv_forecast_cache else None
        if cached and sum(cached) > 0:
            return cached

        sensor_id = self._config.get("solar_forecast_sensor", "")
        total_kwh = self._safe_state(sensor_id, fallback=0.0)
        total_wh = total_kwh * 1000

        if total_wh <= 0:
            return [0.0] * 24

        weights = []
        for h in range(24):
            exponent = -((h - SOLAR_GAUSS_PEAK_HOUR) ** 2) / (2 * SOLAR_GAUSS_SIGMA ** 2)
            weights.append(math.exp(exponent))

        total_weight = sum(weights)
        return [(w / total_weight) * total_wh for w in weights]

    async def _refresh_solar_forecast(self, now_local: datetime) -> None:
        """Haalt de echte uur-voor-uur PV-forecast op via de forecast.solar
        service als de gekoppelde sensor van die integratie komt, en cachet
        die voor _get_pv_hourly_forecast(). Hoogstens eens per 30 minuten
        aangeroepen om de service niet te overbelasten. Bij elke fout of als
        de sensor niet van forecast.solar is, blijft de Gauss-curve de
        terugval (cache leeg laten is daarvoor genoeg)."""
        if not self._config.get("pv_present", False):
            return
        if self._pv_forecast_cache and (now_local - self._pv_forecast_fetched_at).total_seconds() < 1800:
            return

        sensor_id = self._config.get("solar_forecast_sensor", "")
        if not sensor_id:
            return

        try:
            entity_entry = er.async_get(self.hass).async_get(sensor_id)
            if entity_entry is None or entity_entry.platform != "forecast_solar" or not entity_entry.config_entry_id:
                return

            response = await self.hass.services.async_call(
                "forecast_solar", "get_forecast",
                {"config_entry": entity_entry.config_entry_id, "resolution": "hourly"},
                blocking=True, return_response=True,
            )
            wh_period = (response or {}).get("wh_period", {})
            today = now_local.date()
            hourly = [0.0] * 24
            for ts_str, wh in wh_period.items():
                try:
                    ts_local = datetime.fromisoformat(ts_str).astimezone()
                except ValueError:
                    continue
                if ts_local.date() == today:
                    hourly[ts_local.hour] = float(wh)

            if sum(hourly) > 0:
                self._pv_forecast_cache = {"hourly_wh": hourly}
                self._pv_forecast_fetched_at = now_local
        except Exception as exc:
            _LOGGER.debug("BatteryLabs: forecast.solar service-call mislukt (%s), val terug op Gauss-curve", exc)

    def _estimated_savings_24h(self, plan: dict) -> float:
        """Netkosten zonder batterij min netkosten met batterij, volgens het plan."""
        end = datetime.now(timezone.utc) + timedelta(hours=24)
        return round(sum(plan[ts].get("saving_eur", 0.0) for ts in self._plan_keys_sorted if ts < end), 4)

    def _evaluate_forecast_learning(self, now_local, actual_load_kw, actual_pv_w):
        """Vergelijkt na elk uur de voorspelling met het gemiddelde van dat hele uur."""
        hour_key = now_local.strftime("%Y-%m-%d-%H")
        key, load_w, pv_w, n = self._hour_acc
        did_eval = False
        if key != hour_key:
            # Minder dan een half uur gemeten (herstart): geen eerlijke vergelijking.
            if n >= 30:
                did_eval = forecast_learning.evaluate_hour(self._forecast_learning, key, pv_w / n, load_w / n)
            load_w, pv_w, n = 0.0, 0.0, 0
        self._hour_acc = (hour_key, load_w + actual_load_kw * 1000, pv_w + actual_pv_w, n + 1)
        if did_eval:
            self.data["forecast_leren_samenvatting"] = forecast_learning.summary_text(self._forecast_learning)
            self.data["forecast_leren_pv_nauwkeurigheid"] = forecast_learning.accuracy_pct(
                self._forecast_learning.pv_last_error_pct, self._forecast_learning.pv_samples)
            self.data["forecast_leren_verbruik_nauwkeurigheid"] = forecast_learning.accuracy_pct(
                self._forecast_learning.load_last_error_pct, self._forecast_learning.load_samples)

    def _ev_planned_charge_hours(self, plan_entity: str) -> set:
        """Uren waarin een EV-laadintegratie (bv. Tesla Smart Charging) al
        zelf gekozen heeft te laden vanaf het net, op haar eigen goedkope-
        uur-logica -- gebruikt om te voorkomen dat de DP de batterij vooraf
        volpompt voor 'eigenverbruik' dat _self_consume_inputs() toch nooit
        zou toestaan."""
        if not plan_entity:
            return set()
        # "doorlaadvenster": uren waarin de auto boven zijn doelpercentage doorlaadt.
        slots = [
            slot for key in ("laadplan", "doorlaadvenster")
            for slot in self._safe_attribute(plan_entity, key, []) or []
        ]
        hours = set()
        for slot in slots:
            if not slot.get("geselecteerd"):
                continue
            ts = slot.get("tijdstip_iso")
            if not ts:
                continue
            try:
                hours.add(datetime.fromisoformat(ts).astimezone().replace(minute=0, second=0, microsecond=0))
            except (TypeError, ValueError):
                continue
        return hours

    def _apply_ev_exclusion_w(self, net_w: float, step_dt, ev_slot_hours: set, ev_max_charge_kw: float, base_w: float) -> float:
        # shortcut: matcht per heel uur, niet op de exacte slot-resolutie --
        # prima voor deze forecast-nudge, geen veiligheidsmechanisme (dat is
        # _self_consume_inputs(), die reageert op het actuele laadvermogen).
        if ev_max_charge_kw <= 0 or step_dt is None:
            return net_w
        if step_dt.replace(minute=0, second=0, microsecond=0) not in ev_slot_hours:
            return net_w
        # Oude profieluren kunnen de auto nog bevatten, nieuwe niet meer: trek hem
        # eraf tot hooguit het gewone verbruik, nooit het huis zelf.
        return min(net_w, max(base_w, net_w - ev_max_charge_kw * 1000))

    def _ev_blocks_grid_charge(self, slot_start, ev_slot_hours: set, ev_max_charge_kw: float) -> bool:
        """True als de auto dit uur al zelf vanaf het net laadt (Tesla Smart
        Charging heeft het al ingepland) -- netladen voor de batterij is dan
        zinloos, ook al was het DP-optimaal op prijs."""
        if ev_max_charge_kw <= 0 or not hasattr(slot_start, "astimezone"):
            return False
        return slot_start.astimezone().replace(minute=0, second=0, microsecond=0) in ev_slot_hours

    async def _build_plan_dp(self, now_local, price_forecast, profile_weight=1.0):
        if self._dp_building:
            _LOGGER.debug("BatteryLabs: DP-optimizer nog bezig, sla deze rebuild over")
            return

        pv_hourly = self._get_pv_hourly_forecast()
        self.data["_pv_hourly"] = pv_hourly
        self.data["pv_forecast_today_kwh"] = round(sum(pv_hourly) / 1000, 2)

        prices_eur = [e.get("price_eur", self.data["_price_now"]) for e in price_forecast]
        n_hours = len(prices_eur)
        if n_hours == 0:
            self._set_plan({})
            self.data["laad_verkoop_vensters"] = "Geen vensters gepland"
            return
        step_hours = _detect_step_hours(price_forecast)
        self._plan_step_hours = step_hours

        # Begrens het aantal DP-stappen ongeacht de brondata-resolutie of
        # -horizon, zodat de rekentijd (en dus de executor-thread) altijd
        # begrensd blijft -- ongeacht of de prijssensor uur- of kwartierdata
        # levert, of een horizon van 1 dag of 5 dagen aanlevert.
        if n_hours > MAX_DP_PLAN_STEPS:
            price_forecast = price_forecast[:MAX_DP_PLAN_STEPS]
            prices_eur = prices_eur[:MAX_DP_PLAN_STEPS]
            n_hours = MAX_DP_PLAN_STEPS

        day_of_week = now_local.weekday()
        all_profile_vals = [v * 1000 for row in self._profile for v in row if v > 0]
        conservative_w = (sum(all_profile_vals) / len(all_profile_vals)
                          if all_profile_vals else 400.0)
        ev_slot_hours = self._ev_planned_charge_hours(self._config.get("ev_charge_plan_sensor", ""))
        ev_max_charge_kw = float(self._config.get("ev_max_charge_power_kw", 0.0))
        house_load_kwh = []
        pv_surplus_kwh = []
        sustainability = []
        for i, entry in enumerate(price_forecast[:n_hours]):
            hour = entry["hour"].astimezone().hour if hasattr(entry.get("hour"), "astimezone") else (now_local.hour + i) % 24
            weekday = entry["hour"].astimezone().weekday() if hasattr(entry.get("hour"), "astimezone") else day_of_week
            profiel_w = self._profile[weekday][hour] * 1000
            if profiel_w < 1.0:
                profiel_w = conservative_w * 1.2 if 7 <= hour < 22 else conservative_w * 0.6
            base_w = conservative_w * 1.2 if 7 <= hour < 22 else conservative_w * 0.6
            mixed_w = profile_weight * profiel_w + (1 - profile_weight) * base_w
            pv_w = forecast_learning.apply_pv_correction(self._forecast_learning, hour, pv_hourly[hour] if hour < len(pv_hourly) else 0.0)
            mixed_w = forecast_learning.apply_load_correction(self._forecast_learning, hour, mixed_w)
            net_w = max(0.0, mixed_w - pv_w)
            step_dt = entry["hour"].astimezone() if hasattr(entry.get("hour"), "astimezone") else None
            net_w = self._apply_ev_exclusion_w(net_w, step_dt, ev_slot_hours, ev_max_charge_kw, base_w)
            house_load_kwh.append((net_w / 1000.0) * step_hours)
            pv_surplus_kwh.append((max(0.0, pv_w - mixed_w) / 1000.0) * step_hours)
            sustainability.append(entry.get("sustainability", 0))
            if i == 0:
                forecast_learning.record_prediction(self._forecast_learning, now_local.strftime("%Y-%m-%d-%H"), pv_w, mixed_w)

        dp_reserve_floor_soc = float(self.data.get("dp_reserve_floor_soc", DP_RESERVE_FLOOR_SOC_DEFAULT))
        min_soc = self._config.get("min_soc", 10.0)
        cap_kwh = self._cap_wh / 1000.0
        bat_rte = self._bat_profile.rte
        eta = bat_rte ** 0.5

        # Economische slijtagekost i.p.v. een hard cyclusbudget -- zie
        # dp_optimizer.solve() voor de onderbouwing.
        bat_cost_per_module = {"US2000C": 800.0, "US3000C": 1100.0, "US5000": 1600.0}
        battery_replacement_eur = bat_cost_per_module.get(self._bat_profile.model, 1200.0) * self._modules
        wear_coeff_eur = self._bat_profile.degradation_per_cycle(1.0) * battery_replacement_eur
        # Terugleverprijs per stap uit het prijsforecast (Zonneplan levert
        # "return_price" mee). Bij een vast tarief, of als het forecast geen
        # terugleverprijs heeft, geldt de huidige prijs voor de hele horizon.
        feed_in_now = self._get_feed_in_price()
        fixed = self._config.get("feed_in_mode", FEED_IN_MODE_FIXED) == FEED_IN_MODE_FIXED
        feed_in_eur = [
            feed_in_now if fixed or not isinstance(e.get("feed_in_eur"), (int, float)) else e["feed_in_eur"]
            for e in price_forecast[:n_hours]
        ]
        # Zonder salderingsregeling is de terugleverprijs structureel lager dan de
        # inkoopprijs, dus de planner jaagt niet meer op verkoopwinst -- alleen nog
        # op zo min mogelijk netimport (huis zo lang mogelijk overbruggen met de
        # batterij, alleen goedkoop bijladen als dat niet gaat lukken). De DP krijgt
        # hiervoor €0 terugleverwaarde mee; feed_in_eur zelf blijft de echte prijs
        # voor de saving_eur-weergave hieronder.
        dp_feed_in_eur = None
        self._dp_building = True
        t_start = time.monotonic()
        try:
            import functools
            solve_fn = functools.partial(
                dp_optimizer.solve,
                prices_eur=prices_eur,
                house_load_kwh=house_load_kwh,
                sustainability=sustainability,
                start_soc=self.data["soc"],
                cap_kwh=cap_kwh,
                eta=eta,
                max_power_kw=self._inv_profile.power_cont_25c_w * 3 / 1000.0,
                min_soc=max(min_soc, dp_reserve_floor_soc),
                max_soc=95.0,
                wear_coeff_eur=wear_coeff_eur,
                pv_surplus_kwh=pv_surplus_kwh,
                feed_in_eur=dp_feed_in_eur,
                sustainability_weight=0.05,
                step_hours=step_hours,
                # Vooraf meegeven, niet achteraf schrappen: anders rekenen target_soc en
                # de rest van het plan door alsof er wel geladen is.
                no_grid_charge=[
                    self._ev_blocks_grid_charge(e.get("hour"), ev_slot_hours, ev_max_charge_kw)
                    for e in price_forecast[:n_hours]
                ],
            )
            future = self.hass.async_add_executor_job(solve_fn)
            future.add_done_callback(self._on_dp_solve_done)
            try:
                results, expected_cost = await asyncio.wait_for(asyncio.shield(future), timeout=45.0)
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "BatteryLabs: DP-optimizer duurt langer dan 45s (%d stappen van %.2fu) -- "
                    "houd het vorige plan aan voor deze cyclus; de berekening loopt op de "
                    "achtergrond door en meldt zichzelf klaar",
                    n_hours, step_hours,
                )
                return
        except Exception as exc:
            self._dp_building = False
            _LOGGER.warning("BatteryLabs: DP-optimizer faalde (%s), houd het vorige plan aan", exc)
            return

        _LOGGER.info(
            "BatteryLabs: DP-optimizer klaar in %.2fs (%d stappen van %.2fu elk)",
            time.monotonic() - t_start, n_hours, step_hours,
        )
        self.data["dp_expected_cost_eur"] = round(expected_cost, 4)
        plan = {}
        for r in results:
            slot_start = price_forecast[r.hour_offset]["hour"] if r.hour_offset < len(price_forecast) else r.hour_offset
            action = "Ontladen (DP-optimaal)" if r.action_kwh < -0.05 else (
                "Laden (DP-optimaal)" if r.action_kwh > 0.05 else "Vasthouden (DP-optimaal)")
            # dp_optimizer classificeert DISCHARGE_SELL puur op het teken van
            # grid_kwh (ontlaadt meer dan het huis nodig heeft), niet op of dat
            # ook echt iets oplevert. Met feed_in_eur=None hierboven is elke
            # "verkoop" hier sowieso €0 waard -- dus voor dít plan (alleen hier
            # wordt solve() met feed_in_eur=None aangeroepen) is DISCHARGE_SELL
            # betekenisloos en wordt het behandeld als gewoon eigenverbruik.
            target_mode = r.target_mode
            if target_mode == MODE_DISCHARGE_SELL:
                target_mode = MODE_SELF_CONSUME
            # Zelfde rekenwijze als net_cost() in dp_optimizer.
            base_kwh = house_load_kwh[r.hour_offset] - pv_surplus_kwh[r.hour_offset]
            grid_kwh = base_kwh + (r.action_kwh / eta if r.action_kwh > 0 else r.action_kwh * eta)
            without_eur, with_eur = (
                kwh * (r.price_eur if kwh > 0 else feed_in_eur[r.hour_offset]) for kwh in (base_kwh, grid_kwh))
            plan[slot_start] = {
                "saving_eur": without_eur - with_eur,
                "target_soc": r.target_soc, "action": action,
                "reason": f"DP-planning: {r.action_kwh:+.1f} kWh bij €{r.price_eur:.4f}/kWh (incl. slijtagekost, stap {step_hours*60:.0f} min)",
                "price_eur": round(r.price_eur, 5), "sustainability": r.sustainability_score,
                "target_mode": target_mode, "action_kwh": r.action_kwh,
                "soc_floor": r.soc_floor, "soc_ceiling": r.soc_ceiling,
            }
        self._set_plan(plan)
        self.data["laad_verkoop_vensters"] = self._windows_from_plan()

    def _on_dp_solve_done(self, _future) -> None:
        """Wordt aangeroepen zodra de (mogelijk verlaten) executor-thread echt
        klaar is. Pas dan mag een volgende DP-rebuild starten -- anders zou
        een trage berekening (die wait_for al liet verlopen) alsnog naast een
        nieuwe kunnen blijven draaien en de executor-pool uitputten."""
        self._dp_building = False

    def _set_plan(self, plan: dict) -> None:
        """Slaat het plan op en bouwt een gesorteerde sleutel-index zodat
        _plan_entry_at() met bisect kan zoeken (O(log n)) i.p.v. een lineaire
        scan (O(n)) -- essentieel nu kwartier-data het plan 4-5x groter maakt."""
        self._plan = plan
        self._plan_keys_sorted = sorted(
            k for k in plan.keys() if hasattr(k, "tzinfo")
        )

    def _plan_entry_at(self, dt_utc: datetime) -> dict:
        step = timedelta(hours=self._plan_step_hours or 1.0)
        if self._plan_keys_sorted:
            idx = bisect.bisect_right(self._plan_keys_sorted, dt_utc) - 1
            if 0 <= idx < len(self._plan_keys_sorted):
                ts = self._plan_keys_sorted[idx]
                if ts <= dt_utc < ts + step:
                    return self._plan.get(ts, {})
        if not self._plan:
            return {}
        return self._plan.get(dt_utc.astimezone().hour, {})

    def _ramp_power(self, i: int, target_w: float, dt: float, ramp_state: list) -> float:
        prev = ramp_state[i]
        max_step = CHARGE_RAMP_W_PER_S * dt
        if target_w >= prev:
            new = min(target_w, prev + max_step)
        else:
            new = max(target_w, prev - max_step)
        ramp_state[i] = new
        return new

    def _ramp_charge(self, i: int, target_w: float, dt: float) -> float:
        return self._ramp_power(i, target_w, dt, self._charge_ramp_w)

    def _ramp_discharge(self, i: int, target_w: float, dt: float) -> float:
        return self._ramp_power(i, target_w, dt, self._discharge_ramp_w)

    def _dispatch_solar_charge(self, i: int, p_phase: float, house_has_solar_surplus: bool,
                                soc: float, charge_ceiling: float, max_charge_w: float,
                                inv_max_per_phase: float, dt: float, budget_w: float):
        """Zon-overschot-laden voor fase i -- heeft in elke modus die 'm
        aanroept (auto/self_consume_only/discharge_only) altijd voorrang,
        maar alleen als het huis als geheel exporteert (anders is een enkele
        exporterende fase bij fase-onbalans geen PV-overschot).
        budget_w is het resterende huis-brede overschot (|p_net_real| bij
        fase-onbalans begrensd dit tot wat er écht over is -- zonder dit zou
        een fase die lokaal veel exporteert terwijl een andere fase evenveel
        importeert, meer laden dan het huis per saldo exporteert, met het
        verschil stilletjes van het net getrokken.
        Retourneert (geladen vermogen, nieuw resterend budget), of
        (None, budget_w) als deze regel niet van toepassing is."""
        if not (house_has_solar_surplus and p_phase < -SOLAR_SURPLUS_PHASE_THRESHOLD_W and soc < charge_ceiling):
            return None, budget_w
        target = min(abs(p_phase), inv_max_per_phase, max_charge_w / 3, budget_w)
        charged = self._ramp_charge(i, target, dt)
        self._discharge_ramp_w[i] = 0.0
        return charged, max(0.0, budget_w - charged)

    def _finish_cycle_flags(self, soc: float, soc_charge_max: float,
                             ps_active_this_cycle: bool, sell_active: bool) -> None:
        """Gemeenschappelijke staart na de per-fase dispatch-loop (auto/
        self_consume_only/discharge_only): peak-shaving/verkoop-status en de
        laadplafond-hysteresis (99,9% -> 98,9%)."""
        self.data["peak_shaving_actief"] = ps_active_this_cycle
        self._sell_active = sell_active
        self.data["verkoop_actief"] = sell_active
        if soc >= soc_charge_max:
            self._soc_full_hold = True
        elif soc < soc_charge_max - 1.0:
            self._soc_full_hold = False

    def _dispatch_self_consume(self, p_net_phases: list, p_net_real: float,
                                inv_max_per_phase: float, max_discharge_w: float) -> list:
        """Fase-saldering-aware eigenverbruik-ontlading: bepaalt eerst het
        huis-totaal (p_net_real). Daaronder: niets doen. Daarboven: verdeel de
        benodigde ontlading alleen over de fasen die zélf importeren
        (p_phase > 0), naar rato van elke fase's aandeel in de totale import --
        een fase die al exporteert krijgt nooit ontlading toegewezen, ook al
        zou het huis-totaal dat toelaten. Elke fase blijft hard begrensd door
        zijn eigen omvormer-ontlaadlimiet; overschot wordt herverdeeld over de
        resterende fasen met nog headroom. Retourneert per fase het (positieve)
        gevraagde ontlaadvermogen -- ramping gebeurt door de aanroeper."""
        targets = [0.0, 0.0, 0.0]
        if p_net_real <= POWER_ACTIVE_THRESHOLD_W:
            return targets

        importing = [i for i in range(3) if p_net_phases[i] > POWER_ACTIVE_THRESHOLD_W]
        if not importing:
            return targets
        total_import = sum(p_net_phases[i] for i in importing)
        needed_total = min(p_net_real, total_import)

        per_phase_limit = min(inv_max_per_phase, max_discharge_w / 3)
        headroom = {i: per_phase_limit for i in importing}
        alloc = {i: 0.0 for i in importing}
        for i in importing:
            share = needed_total * (p_net_phases[i] / total_import)
            take = min(share, headroom[i])
            alloc[i] = take
            headroom[i] -= take

        shortfall = needed_total - sum(alloc.values())
        while shortfall > POWER_ACTIVE_THRESHOLD_W:
            avail = [i for i in importing if headroom[i] > POWER_ACTIVE_THRESHOLD_W]
            if not avail:
                break
            share_each = shortfall / len(avail)
            progressed = False
            for i in avail:
                take = min(share_each, headroom[i])
                if take > 0:
                    alloc[i] += take
                    headroom[i] -= take
                    shortfall -= take
                    progressed = True
            if not progressed:
                break

        for i, take in alloc.items():
            if take > POWER_ACTIVE_THRESHOLD_W:
                targets[i] = take
        return targets

    def _self_consume_inputs(self, p_net_phases: list, p_net_real: float) -> tuple:
        """p_net_real/p_net_phases min het actuele laadvermogen van de auto --
        zodat eigenverbruik nooit de batterij leegtrekt om de auto te laden;
        die trekt gewoon rechtstreeks van het net (een EV-laadintegratie
        regelt zelf al wanneer dat goedkoop is). Alleen voor de
        eigenverbruik-dispatch -- overal elders in handle_p1_update blijven
        de ruwe P1-waarden gelden."""
        ev_w = self._safe_state(self._config.get("ev_charging_power_sensor", "")) * 1000
        if ev_w <= POWER_ACTIVE_THRESHOLD_W or p_net_real <= 0:
            return p_net_phases, p_net_real
        adjusted_real = max(0.0, p_net_real - ev_w)
        scale = adjusted_real / p_net_real
        return [p * scale if p > 0 else p for p in p_net_phases], adjusted_real

    async def handle_p1_update(self, event=None):
        now = datetime.now()
        now_local = now.astimezone()
        raw_dt = (now - self._last_run).total_seconds()
        self._last_run = now
        if raw_dt <= 0:
            return
        self.data["_last_update_gap_s"] = round(raw_dt, 1)
        if raw_dt > UPDATE_GAP_WARNING_THRESHOLD_S:
            self.data["_update_gaps_count"] += 1
            _LOGGER.warning(
                "BatteryLabs: %.0fs tussen P1-updates (bv. door een HA-herstart) -- "
                "dt blijft voor de dispatch-berekening geclipt op 5s, dit gat is "
                "dus niet meegerekend in energie/kosten voor die periode.",
                raw_dt,
            )
        # dt blijft geclipt op 5s voor de dispatch-berekening zelf -- anders
        # fantaseert een gemist interval (HA-herstart, trage sensor) een grote
        # vermogens-/energiesprong. Het gat zelf is hierboven al zichtbaar
        # gemaakt i.p.v. stilzwijgend genegeerd.
        dt = min(raw_dt, 5.0)

        p_net_phases = []
        for i in range(1, 4):
            imp = self._safe_state(self._config.get(f"l{i}_import_kw", "")) * 1000
            exp = self._safe_state(self._config.get(f"l{i}_export_kw", "")) * 1000
            p_net_phases.append(imp - exp)

        p_net_real = sum(p_net_phases)
        self.data["p_net_real"] = p_net_real

        zonneplan_id = self._config.get("zonneplan_sensor", "")
        price = self._safe_state(zonneplan_id, fallback=0.0)
        if price > 10.0:
            price = price / ZONNEPLAN_PRICE_DIVISOR
        self.data["_price_now"] = price
        fixed_price = float(self._config.get("fixed_price_eur", 0.25))
        grid_price_now = price if zonneplan_id else fixed_price
        feed_in_price_now = self._get_feed_in_price()
        t_out = self._safe_state(self._config.get("temp_sensor", ""), fallback=20.0)

        t_bat = self.data["t_bat"]

        # Batterijverwarming: zit in direct contact met de cellen en ontlaadt dus
        # de batterij zelf (zie p_bat_phases hieronder) i.p.v. los huisverbruik
        # te zijn. Hysteresis voorkomt snel aan/uit schakelen rond het instelpunt.
        if t_bat < BATTERY_HEATER_SETPOINT_C:
            self.data["batterij_verwarming_actief"] = True
        elif t_bat > BATTERY_HEATER_SETPOINT_C + BATTERY_HEATER_HYSTERESIS_C:
            self.data["batterij_verwarming_actief"] = False
        heater_power_w = BATTERY_HEATER_POWER_W if self.data["batterij_verwarming_actief"] else 0.0
        heater_energy_kwh_step = heater_power_w * dt / 3_600_000.0
        self.data["batterij_verwarming_vermogen_w"] = heater_power_w
        self.data["batterij_verwarming_energie_kwh"] += heater_energy_kwh_step
        if heater_power_w > 0:
            heater_cost_delta = (heater_power_w / 1000) * (dt / 3600) * grid_price_now
            self.data["cost_heater_eur"] += heater_cost_delta
            self.data["savings_today_eur"] -= heater_cost_delta
            self.data["savings_month_eur"] -= heater_cost_delta
        temp_factor = self._bat_profile.capacity_factor_at_temp(t_bat)
        cap_wh_effective = self._cap_wh * temp_factor
        max_charge_w = self._bat_profile.max_charge_power_w(self._modules, t_bat, self.data["soc"])
        max_discharge_w = self._bat_profile.max_discharge_power_w(self._modules, t_bat)
        inv_max_per_phase = self._inv_profile.power_at_temp(
            max(self.data["t_inv1"], self.data["t_inv2"], self.data["t_inv3"])
        )

        p_bat_phases = [0.0, 0.0, 0.0]
        soc = self.data["soc"]
        min_soc = self._config.get("min_soc", 10.0)
        SOC_CHARGE_MAX = 99.9
        mode = self.data["mode"]
        ps_active_this_cycle = False
        sell_active = False
        target_mode = None
        current_plan = None

        if mode == MODE_FORCE_CHARGE:
            if soc < SOC_CHARGE_MAX:
                charge_per_phase = min(inv_max_per_phase, max_charge_w / 3)
                p_bat_phases = [charge_per_phase] * 3
            self.data["peak_shaving_actief"] = False
            self._sell_active = False
            self.data["verkoop_actief"] = False

        elif mode == MODE_HOLD:
            # Bevriest laden én ontladen volledig -- ook gratis PV-overschot
            # wordt hier bewust genegeerd (dit is de enige modus die dat doet).
            # Veiligheid (dt-gap, batterijverwarming, hoofdzekering) blijft
            # hierboven altijd actief, ongeacht modus.
            self._charge_ramp_w = [0.0, 0.0, 0.0]
            self._discharge_ramp_w = [0.0, 0.0, 0.0]
            self.data["peak_shaving_actief"] = False
            self._sell_active = False
            self.data["verkoop_actief"] = False

        elif mode in (MODE_SELF_CONSUME_ONLY, MODE_DISCHARGE_ONLY):
            # Handmatige overrides zonder DP-handel: alleen PV-overschot +
            # resp. fase-saldering-aware eigenverbruik, of vol geforceerd
            # ontladen tot de verkoop-vloer. Geen netladen, geen DP-plan.
            charge_ceiling = SOC_CHARGE_MAX - (1.0 if self._soc_full_hold else 0.0)
            house_has_solar_surplus = p_net_real < -SOLAR_SURPLUS_PHASE_THRESHOLD_W
            solar_budget_w = abs(p_net_real) if house_has_solar_surplus else 0.0

            if mode == MODE_SELF_CONSUME_ONLY:
                discharge_floor = min_soc + SELF_CONSUME_RESERVE_MARGIN_PCT
                sc_phases, sc_real = self._self_consume_inputs(p_net_phases, p_net_real)
                self_consume_targets = self._dispatch_self_consume(
                    sc_phases, sc_real, inv_max_per_phase, max_discharge_w,
                )
            else:
                sell_reserve_soc = float(self._config.get("sell_reserve_soc", 30.0))
                discharge_floor = max(min_soc + SELL_RESERVE_MIN_SOC_MARGIN_PCT, sell_reserve_soc)
                self_consume_targets = None

            for i in range(3):
                p_phase = p_net_phases[i]

                charged, solar_budget_w = self._dispatch_solar_charge(
                    i, p_phase, house_has_solar_surplus, soc, charge_ceiling,
                    max_charge_w, inv_max_per_phase, dt, solar_budget_w,
                )
                if charged is not None:
                    p_bat_phases[i] = charged
                    continue

                self._charge_ramp_w[i] = 0.0

                soc_ok = (soc > discharge_floor) or (self._ps_active and soc > discharge_floor - 1.5)
                if soc_ok:
                    if mode == MODE_DISCHARGE_ONLY:
                        raw_target = min(inv_max_per_phase, max_discharge_w / 3)
                        deliver = self._ramp_discharge(i, raw_target, dt)
                        p_bat_phases[i] = -deliver
                        if deliver > POWER_ACTIVE_THRESHOLD_W:
                            ps_active_this_cycle = True
                            sell_active = True
                        continue
                    elif self_consume_targets[i] > 0:
                        deliver = self._ramp_discharge(i, self_consume_targets[i], dt)
                        p_bat_phases[i] = -deliver
                        if deliver > POWER_ACTIVE_THRESHOLD_W:
                            ps_active_this_cycle = True
                        continue

                self._discharge_ramp_w[i] = 0.0

            self._finish_cycle_flags(soc, SOC_CHARGE_MAX, ps_active_this_cycle, sell_active)

        elif mode == MODE_AUTO:

            # Eén waarheidsbron: lees het huidige DP-plan-vak en voer het uit.
            # Geen eigen blok-zoek/classificatie meer -- de DP (dp_optimizer.solve(),
            # aangeroepen vanuit _build_plan_dp) heeft dat al over de volledige
            # horizon geoptimaliseerd, inclusief slijtagekost en PV-overschot.
            now_utc = now.astimezone(timezone.utc)
            current_plan = self._plan_entry_at(now_utc)
            target_mode = current_plan.get("target_mode") if current_plan else None

            charge_ceiling = SOC_CHARGE_MAX - (1.0 if self._soc_full_hold else 0.0)
            # soc_floor uit het DP-plan is de band voor déze stap (zie
            # dp_optimizer.DPResult) -- de snelle loop gebruikt 'm als vloer
            # i.p.v. een losse bridge-reserve-berekening: de DP heeft "genoeg
            # SoC tot het volgende goedkope blok" al verdisconteerd in zijn
            # per-stap SoC-traject over de volledige horizon.
            discharge_floor = current_plan.get("soc_floor", min_soc + 2.0) if current_plan else min_soc + 2.0
            discharge_floor = max(min_soc, discharge_floor)
            sell_reserve_soc = float(self._config.get("sell_reserve_soc", 30.0))
            sell_floor = max(min_soc + SELL_RESERVE_MIN_SOC_MARGIN_PCT, sell_reserve_soc)

            house_has_solar_surplus = p_net_real < -SOLAR_SURPLUS_PHASE_THRESHOLD_W
            solar_budget_w = abs(p_net_real) if house_has_solar_surplus else 0.0

            # Hoofdzekering-bescherming: per fase mag huislast + batterijlading
            # nooit boven dit vermogen komen (fuse_ampere * 230V * veiligheidsmarge).
            fuse_capacity_w_per_phase = (
                float(self._config.get("fuse_ampere", FUSE_AMPERE_DEFAULT)) * GRID_VOLTAGE_V
                * (float(self._config.get("fuse_safety_pct", FUSE_SAFETY_PCT_DEFAULT)) / 100.0))

            # DP-geplande vermogen (pack-totaal) voor déze stap, verdeeld over
            # 3 fasen -- action_kwh is al een gemiddeld vermogen over de
            # stapduur (dp_optimizer.solve() discretiseert in action_step_kw).
            plan_power_w_per_phase = 0.0
            if current_plan and target_mode in (MODE_CHARGE_GRID, MODE_DISCHARGE_SELL):
                step_h = self._plan_step_hours or 1.0
                plan_power_w_per_phase = abs(current_plan.get("action_kwh", 0.0)) * 1000.0 / step_h / 3.0

            sc_phases, sc_real = self._self_consume_inputs(p_net_phases, p_net_real)
            self_consume_targets = self._dispatch_self_consume(
                sc_phases, sc_real, inv_max_per_phase, max_discharge_w,
            )

            # Terwijl de auto echt laadt is netladen voor de batterij zinloos --
            # je stopt dan grid-stroom in twee accu's tegelijk. Val voor déze
            # cyclus terug op eigenverbruik (dekt alleen het overige huisverbruik,
            # sc_real/sc_phases sluiten de auto immers al uit) i.p.v. het
            # DP-plan te negeren voor de rest van de dag.
            ev_charging_live = self._safe_state(
                self._config.get("ev_charging_power_sensor", "")) * 1000 > POWER_ACTIVE_THRESHOLD_W
            effective_target_mode = (
                MODE_SELF_CONSUME if target_mode == MODE_CHARGE_GRID and ev_charging_live else target_mode
            )
            # Bij IDLE/Vasthouden telt eigenverbruik ook mee als de dagprijs-
            # spread de arbitragedrempel niet eens haalt (arbitrage_actief=
            # False) -- dan is "SoC vasthouden voor later" sowieso niks
            # waard, dus dekt de batterij gewoon het actuele huisverbruik.
            self_consume_eligible = (
                effective_target_mode == MODE_SELF_CONSUME or not current_plan
                or (effective_target_mode == MODE_IDLE and not self.data.get("arbitrage_actief", False))
            )

            for i in range(3):
                p_phase = p_net_phases[i]

                # 1. Zon-overschot -- laden heeft hier altijd voorrang, ongeacht
                #    het DP-plan (opladen op gratis energie is nooit verkeerd),
                #    maar alleen als het huis als geheel exporteert (anders is
                #    een enkele exporterende fase bij fase-onbalans geen PV-overschot).
                charged, solar_budget_w = self._dispatch_solar_charge(
                    i, p_phase, house_has_solar_surplus, soc, charge_ceiling,
                    max_charge_w, inv_max_per_phase, dt, solar_budget_w,
                )
                if charged is not None:
                    p_bat_phases[i] = charged
                    continue

                # 2. DP-plan: laden op het net.
                if effective_target_mode == MODE_CHARGE_GRID and soc < charge_ceiling:
                    fuse_headroom_w = max(0.0, fuse_capacity_w_per_phase - max(0.0, p_phase))
                    target = min(plan_power_w_per_phase, inv_max_per_phase, max_charge_w / 3, fuse_headroom_w)
                    p_bat_phases[i] = self._ramp_charge(i, target, dt)
                    self._discharge_ramp_w[i] = 0.0
                    continue

                self._charge_ramp_w[i] = 0.0

                # 2b. DP-plan: verkopen -- vol beschikbaar ontlaadvermogen, het
                #     huisverbruik wordt hierdoor altijd mee gedekt en het
                #     overschot gaat het net op. Harde vloer als guard tegen
                #     SoC-drift t.o.v. het geplande traject (de DP respecteert
                #     min_soc zelf al bij het plannen, dit is een extra net).
                if effective_target_mode == MODE_DISCHARGE_SELL:
                    sell_soc_ok = (soc > sell_floor) or (self._ps_active and soc > sell_floor - 1.5)
                    if sell_soc_ok:
                        raw_target = min(plan_power_w_per_phase, inv_max_per_phase, max_discharge_w / 3)
                        deliver = self._ramp_discharge(i, raw_target, dt)
                        p_bat_phases[i] = -deliver
                        if deliver > POWER_ACTIVE_THRESHOLD_W:
                            ps_active_this_cycle = True
                            sell_active = True
                        continue

                # 3. DP-plan: eigenverbruik -- fase-saldering-aware, zie
                #    _dispatch_self_consume(). Alleen uitvoeren als de DP dit
                #    voor déze stap plant, of als het plan ontbreekt/verlopen
                #    is (fallback, geen blok-zoek meer -- simpelweg altijd
                #    veilig eigenverbruik dekken zolang er geen actueel advies is).
                if self_consume_eligible and self_consume_targets[i] > 0:
                    soc_ok = (soc > discharge_floor) or (self._ps_active and soc > discharge_floor - 1.5)
                    if soc_ok:
                        deliver = self._ramp_discharge(i, self_consume_targets[i], dt)
                        p_bat_phases[i] = -deliver
                        if deliver > POWER_ACTIVE_THRESHOLD_W:
                            ps_active_this_cycle = True
                        continue

                # 4. Anders (IDLE, of plan-actie niet van toepassing deze stap):
                #    standby -- reserve beschermd, het net dekt het verbruik.
                self._discharge_ramp_w[i] = 0.0

            self._finish_cycle_flags(soc, SOC_CHARGE_MAX, ps_active_this_cycle, sell_active)
        self._ps_active = ps_active_this_cycle

        # Thermische bescherming staat los van de gekozen strategie -- de
        # verwarming ontlaadt de batterij ongeacht modus (ook in Vasthouden).
        if heater_power_w > 0:
            p_bat_phases[0] -= heater_power_w

        p_total_raw = sum(p_bat_phases)
        eff = self._inv_profile.efficiency_at_load(abs(p_total_raw))
        p_eff = p_total_raw * eff if eff > 0 else 0.0

        self.data.update({
            "p1": p_bat_phases[0], "p2": p_bat_phases[1], "p3": p_bat_phases[2],
            "p_total": p_total_raw,
        })

        for i in range(1, 4):
            val = self.data[f"p{i}"]
            sk = f"inv_l{i}_stat"
            self.data[sk] = (
                "Standby" if abs(val) < POWER_ACTIVE_THRESHOLD_W
                else "Laden" if val > 0
                else "Ontladen"
            )

        bat_rte    = self._bat_profile.rte
        p_loss_bat = (1.0 - bat_rte) * abs(p_total_raw)
        t_bat_ss   = t_out + 0.008 * p_loss_bat + BATTERY_HEATER_THERMAL_GAIN_C_PER_W * heater_power_w
        if self._t_bat_internal == 20.0 and self.data["t_bat"] != 20.0:
            self._t_bat_internal = self.data["t_bat"]
        self._t_bat_internal += (dt / 800.0) * (t_bat_ss - self._t_bat_internal)
        self._t_bat_internal = max(
            self._bat_profile.temp_discharge_min_c,
            min(self._t_bat_internal, self._bat_profile.temp_discharge_max_c)
        )
        self.data["t_bat"] = round(self._t_bat_internal, 1)

        R_th_inv  = 0.015
        tau_inv   = 300.0
        inv_max_t = self._inv_profile.temp_operating_max_c
        for i, pk in enumerate(["p1", "p2", "p3"], start=1):
            p_inv  = abs(self.data[pk])
            t_key  = f"t_inv{i}"
            t_ss   = t_out + R_th_inv * p_inv
            if self._t_inv_internal[i-1] == 25.0 and self.data[t_key] != 25.0:
                self._t_inv_internal[i-1] = self.data[t_key]
            self._t_inv_internal[i-1] += (dt / tau_inv) * (t_ss - self._t_inv_internal[i-1])
            self._t_inv_internal[i-1] = max(
                t_out - 5.0,
                min(self._t_inv_internal[i-1], inv_max_t)
            )
            self.data[t_key] = round(self._t_inv_internal[i-1], 1)

        self.data["t_inv_avg"] = round(
            (self.data["t_inv1"] + self.data["t_inv2"] + self.data["t_inv3"]) / 3, 1
        )

        t_bat = self.data["t_bat"]
        if t_bat > TEMP_BAT_WARNING_HIGH:
            health = "Warning: Overheating"
        elif t_bat < TEMP_BAT_CAUTION_LOW:
            health = "Caution: Low Temp"
        elif soc < min_soc + 2:
            health = "Caution: Low Battery"
        elif self.data["soh"] < SOH_WARNING_THRESHOLD:
            health = "Warning: High Degradation"
        elif t_bat < self._bat_profile.temp_charge_min_c:
            health = "Caution: Charging blocked (temp)"
        else:
            health = "Healthy"
        self.data["health_msg"] = health

        if p_net_real < 0:
            overschot = abs(p_net_real)
            self.data["solar_to_bat"] = min(overschot, max(0.0, p_total_raw))
            self.data["solar_to_grid"] = max(0.0, overschot - self.data["solar_to_bat"])
        else:
            self.data["solar_to_bat"] = 0.0
            self.data["solar_to_grid"] = 0.0

        if p_total_raw < -50:
            usable_wh = ((soc - min_soc) / 100) * cap_wh_effective
            self.data["time_to_empty"] = self._format_time(usable_wh / abs(p_total_raw))
            self.data["time_to_full"] = "N.v.t."
        elif p_total_raw > 50:
            needed_wh = ((100 - soc) / 100) * cap_wh_effective
            self.data["time_to_full"] = self._format_time(needed_wh / p_total_raw)
            self.data["time_to_empty"] = "N.v.t."
        else:
            self.data["time_to_empty"] = "N.v.t."
            self.data["time_to_full"] = "N.v.t."

        if p_total_raw > 0:
            energy_in_delta = (p_eff / 1000) * (dt / 3600)
            self.data["energy_in"] += energy_in_delta
            # Welk deel van dit laadvermogen kwam uit PV-overschot vs. het net --
            # zelfde onderscheid dat solar_to_bat hierboven al per fase/totaal
            # maakt, hier gebruikt om de kosten/kWh-cijfers kloppend te splitsen.
            solar_fraction = (
                min(self.data["solar_to_bat"], p_total_raw) / p_total_raw
                if p_total_raw > 0 else 0.0
            )
            grid_fraction = 1.0 - solar_fraction
            self.data["energy_charged_solar_kwh"] += energy_in_delta * solar_fraction
            self.data["energy_charged_grid_kwh"] += energy_in_delta * grid_fraction
            if grid_fraction > 0:
                grid_cost_delta = energy_in_delta * grid_fraction * grid_price_now
                self.data["cost_grid_charge_eur"] += grid_cost_delta
                self.data["savings_today_eur"] -= grid_cost_delta
                self.data["savings_month_eur"] -= grid_cost_delta
        elif p_total_raw < -POWER_ACTIVE_THRESHOLD_W:
            energy_out_delta = (abs(p_eff) / 1000) * (dt / 3600)
            self.data["energy_out"] += energy_out_delta
            if self._cap_kwh > 0:
                dod_this_step = energy_out_delta / self._cap_kwh
                self.data["cycles"] = round(
                    self.data.get("cycles", 0.0) + dod_this_step, 4
                )
                soh_loss = self._bat_profile.degradation_per_cycle(dod_this_step)
                self.data["soh"] = max(0.0, self.data["soh"] - soh_loss * 100)
                self.data["_soh_loss_today"] = self.data.get("_soh_loss_today", 0.0) + soh_loss * 100

            # Verkoop (duurste blok, zie Regel 2b) levert de terugleverprijs op;
            # ontladen voor eigenverbruik bespaart de huidige inkoopprijs die
            # anders bij het net was ingekocht. De batterijverwarming telt hier
            # niet mee -- die kost is al apart geboekt via cost_heater_eur
            # hierboven, dus zonder aftrek zou dezelfde energie dubbel tellen
            # (als kost én als besparing).
            billable_energy_out = max(0.0, energy_out_delta - heater_energy_kwh_step)
            sell_fraction = 1.0 if self.data.get("verkoop_actief", False) else 0.0
            self_fraction = 1.0 - sell_fraction
            self.data["energy_discharged_sold_kwh"] += billable_energy_out * sell_fraction
            self.data["energy_discharged_self_kwh"] += billable_energy_out * self_fraction
            export_delta = billable_energy_out * sell_fraction * feed_in_price_now
            self_delta = billable_energy_out * self_fraction * grid_price_now
            self.data["savings_export_eur"] += export_delta
            self.data["savings_self_consumption_eur"] += self_delta
            self.data["savings_today_eur"] += export_delta + self_delta
            self.data["savings_month_eur"] += export_delta + self_delta

        self.data["savings"] = (
            self.data["savings_self_consumption_eur"] + self.data["savings_export_eur"]
            - self.data["cost_grid_charge_eur"] - self.data["cost_heater_eur"]
        )

        if self.data["energy_in"] > 0.01:
            raw_rte = (self.data["energy_out"] / self.data["energy_in"]) * 100
            self.data["rte"] = round(min(raw_rte, 99.0), 1)

        new_soc = soc + (p_eff * (dt / 3600) / cap_wh_effective) * 100
        self.data["soc"] = max(0.0, min(100.0, new_soc))

        # Verwarming put rechtstreeks uit de cellen (DC-zijde, vóór de omvormer)
        # en komt dus nooit als AC-vermogen op het net -- hier weer optellen om
        # de net-simulatie op het dispatch-besluit te baseren, niet op de
        # interne onttrekking (anders "exporteert" de verwarming zichzelf).
        self.data["sim_p_total"] = p_net_real + p_total_raw + heater_power_w
        self.data["sim_p1"] = p_net_phases[0] + p_bat_phases[0] + heater_power_w
        self.data["sim_p2"] = p_net_phases[1] + p_bat_phases[1]
        self.data["sim_p3"] = p_net_phases[2] + p_bat_phases[2]

        self.data["v_dc"] = self._bat_profile.voltage_at_soc(self.data["soc"] / 100)
        v_dc_safe = max(self.data["v_dc"], DC_VOLTAGE_MIN)
        self.data["i_dc"] = self.data["p_total"] / v_dc_safe

        self.data["status"] = (
            "Laden" if p_total_raw > 50
            else "Ontladen" if p_total_raw < -50
            else "Standby"
        )

        self._update_actie_uitleg(p_total_raw, p_net_phases, price, soc, min_soc,
                                   target_mode, current_plan, mode)

        if (now - self._last_save).total_seconds() >= SAVE_INTERVAL_S:
            self._last_save = now
            await self._async_save_data()

        for cb in self._listeners:
            try:
                cb()
            except Exception:
                pass

    def _update_actie_uitleg(self, p_total_raw, p_net_phases, price,
                              soc, min_soc, target_mode=None, current_plan=None,
                              mode=MODE_AUTO):
        """Leest -- i.p.v. de dispatch opnieuw te interpreteren -- rechtstreeks
        het DP-plan (target_mode/reason/price_eur) dat handle_p1_update net
        heeft uitgevoerd. Eén waarheidsbron, geen losse re-classificatie.
        `mode` onderscheidt DP-gestuurde tekst (auto) van handmatige overrides."""
        p_net_total = sum(p_net_phases)
        p_bat = p_total_raw
        current_plan = current_plan or {}

        uitleg = ""
        reden  = ""
        if mode == MODE_HOLD:
            uitleg = "⏸ Vasthouden (handmatige modus) — laden en ontladen bevroren"
            reden  = f"Handmatig ingesteld. SoC {soc:.0f}% blijft ongewijzigd (afgezien van veiligheid)."

        elif mode == MODE_FORCE_CHARGE and p_bat > POWER_ACTIVE_THRESHOLD_W:
            kw = p_bat / 1000
            uitleg = f"⚡ Noodlading {kw:.1f} kW (handmatige modus) — laden tot volledig vol"
            reden  = f"Handmatig ingesteld, negeert prijs en DP-plan. SoC {soc:.0f}%."

        elif abs(p_bat) < POWER_ACTIVE_THRESHOLD_W:
            if soc <= min_soc + 0.2:
                uitleg  = f"⏸ Batterij in rust — SoC {soc:.0f}% op minimum ({min_soc:.0f}%)"
                reden   = "Batterij beschermt zichzelf. Zodra SoC stijgt boven minimum herstart de sturing."
            elif soc >= 99.0:
                uitleg  = "⏸ Batterij vol — wacht op verbruik of gunstig verkoopmoment"
                reden   = f"SoC {soc:.0f}% — volledig opgeladen."
            elif abs(p_net_total) < POWER_ACTIVE_THRESHOLD_W:
                uitleg  = "⏸ Standby — huis in balans, geen actie nodig"
                reden   = f"Geen netto import of export. SoC {soc:.0f}%, prijs €{price:.4f}/kWh."
            elif target_mode == MODE_IDLE:
                uitleg  = "⏸ Standby — DP-plan houdt SoC vast voor later"
                reden   = current_plan.get("reason", f"SoC {soc:.0f}%")
            elif target_mode == MODE_CHARGE_GRID:
                uitleg  = "⏸ Standby — laadplafond bereikt"
                reden   = f"SoC {soc:.0f}% zit al op of boven het laadplafond, dus wordt het geplande laden overgeslagen."
            else:
                uitleg  = "⏸ Standby"
                reden   = f"SoC {soc:.0f}%"

        elif p_bat > POWER_ACTIVE_THRESHOLD_W:
            kw = p_bat / 1000

            if price < PRICE_NEGATIVE_THRESHOLD:
                uitleg = f"⚡ Laden {kw:.1f} kW — prijs NEGATIEF, net betaalt voor afname"
                reden  = f"Stroomprijs €{price:.4f}/kWh. Maximaal laden is nu voordelig."

            elif p_net_total < -SOLAR_SURPLUS_PHASE_THRESHOLD_W:
                pv_kw = abs(p_net_total) / 1000
                uitleg = f"☀️ Laden {kw:.1f} kW — PV overschot {pv_kw:.1f} kW vanuit zon"
                reden  = f"Zonne-energie die anders teruggeleverd zou worden, wordt opgeslagen. Prijs €{price:.4f}/kWh."

            else:
                # Door uitsluiting: geen negatieve prijs, geen zon-overschot --
                # dus moet dit het DP-plan zijn (CHARGE_GRID).
                uitleg = f"💰 Laden {kw:.1f} kW — DP-plan: laden voor duurder uur"
                reden  = current_plan.get(
                    "reason", f"Prijs nu €{price:.4f}/kWh. Opslaan voor hogere prijsperiode.")

        else:
            # Door uitsluiting: dit is de eigenverbruik- of verkoop-uitvoering
            # (target_mode SELF_CONSUME of DISCHARGE_SELL) -- ontladen gebeurt
            # om huisverbruik te dekken, of tijdens het DP-geplande duurste
            # moment ook om te verkopen aan het net.
            kw = abs(p_bat) / 1000
            huis_kw = max(0.0, p_net_total) / 1000
            if target_mode == MODE_DISCHARGE_SELL or mode == MODE_DISCHARGE_ONLY:
                feed_in_price = self._get_feed_in_price()
                export_kw = max(0.0, kw - huis_kw)
                opbrengst = export_kw * feed_in_price
                bron = "handmatige modus" if mode == MODE_DISCHARGE_ONLY else "DP-plan: duurste blok"
                uitleg = f"💶 Verkopen {kw:.1f} kW — {bron}, batterij exporteert naar het net"
                reden  = (f"Huisverbruik gedekt + {export_kw:.1f} kW export. "
                          f"Opbrengst ~€{opbrengst:.4f}/uur bij €{feed_in_price:.4f}/kWh terugleverprijs.")
            else:
                huis_kw = min(huis_kw, kw)  # De rest (zoals de auto) komt gewoon van het net.
                bespaard = huis_kw * price
                suffix = " (handmatige modus)" if mode == MODE_SELF_CONSUME_ONLY else ""
                uitleg = f"🏠 Eigenverbruik{suffix} — {huis_kw:.1f} kW huis gedekt vanuit batterij"
                reden  = (f"Batterij levert {kw:.1f} kW aan het huis (SoC {soc:.0f}%, reserve {min_soc:.0f}%). "
                          f"Netimport vermeden, besparing ~€{bespaard:.4f}/uur bij €{price:.4f}/kWh.")

        self.data["actie_uitleg"] = uitleg
        self.data["actie_reden"]  = reden

    async def update_slow(self, _=None):
        now = datetime.now()
        now_local = now.astimezone()
        dt_slow = min(120.0, max(30.0, (now - self._last_slow_run).total_seconds()))
        self._last_slow_run = now

        today_str = now_local.date().isoformat()
        month_str = now_local.strftime("%Y-%m")
        if self.data.get("_savings_rollup_day") != today_str:
            self.data["_savings_rollup_day"] = today_str
            self.data["savings_today_eur"] = 0.0
        if self.data.get("_savings_rollup_month") != month_str:
            self.data["_savings_rollup_month"] = month_str
            self.data["savings_month_eur"] = 0.0

        t_out = self._safe_state(self._config.get("temp_sensor", ""), fallback=20.0)
        p_net_phases = []
        for i in range(1, 4):
            imp = self._safe_state(self._config.get(f"l{i}_import_kw", "")) * 1000
            exp = self._safe_state(self._config.get(f"l{i}_export_kw", "")) * 1000
            p_net_phases.append(imp - exp)

        await self._refresh_solar_forecast(now_local)
        self.data["_pv_hourly"] = self._get_pv_hourly_forecast()
        self.data["pv_forecast_today_kwh"] = round(sum(self.data["_pv_hourly"]) / 1000, 3)

        # Alleen de echte meter, zonder de auto. De batterij is gesimuleerd: die meter ziet haar
        # nooit, dus haar ontlading hier optellen telt het huisverbruik dubbel.
        ev_kw = max(0.0, self._safe_state(self._config.get("ev_charging_power_sensor", "")))
        # De meter ziet het huis na aftrek van de zon. Het plan trekt de zonverwachting er zelf af,
        # dus de echte opbrengst moet er hier weer bij.
        pv_sensor = self._config.get("pv_power_sensor", "")
        pv_kw = self._safe_state(pv_sensor, fallback=-1.0) if pv_sensor else 0.0
        pv_known = pv_kw >= 0
        p_gross_consumption_kw = max(0.0, sum(p_net_phases) / 1000 + pv_kw - ev_kw)
        if pv_known and p_gross_consumption_kw > 0:
            day = now_local.weekday()
            hour = now_local.hour
            old = self._profile[day][hour]
            self._profile[day][hour] = (
                PROFILE_EMA_ALPHA * p_gross_consumption_kw
                + (1 - PROFILE_EMA_ALPHA) * old
            )
            slot_days = self._profile_days[day][hour]
            slot_days.add(now_local.date().isoformat())
            if len(slot_days) > PROFILE_DAYS_CAP:
                self._profile_days[day][hour] = set(sorted(slot_days)[-PROFILE_DAYS_CAP:])

        self._update_profile_progress()
        if pv_known:
            self._evaluate_forecast_learning(
                now_local, p_gross_consumption_kw,
                pv_kw * 1000 if pv_sensor else self.data["solar_to_bat"] + self.data["solar_to_grid"])
        if now_local.hour != self._last_forecast_record_hour:
            self._last_forecast_record_hour = now_local.hour
            day_rec = now_local.weekday()
            hour_rec = now_local.hour
            profiel_w_rec = self._profile[day_rec][hour_rec] * 1000
            if profiel_w_rec < 1.0:
                all_vals_rec = [v * 1000 for row in self._profile for v in row if v > 0]
                profiel_w_rec = (sum(all_vals_rec) / len(all_vals_rec)) if all_vals_rec else 350.0
            pv_hourly_rec = self.data.get("_pv_hourly", [0.0] * 24)
            pv_w_rec = pv_hourly_rec[hour_rec] if hour_rec < len(pv_hourly_rec) else 0.0
            forecast_learning.record_prediction(
                self._forecast_learning,
                now_local.strftime("%Y-%m-%d-%H"),
                pv_w_rec,
                profiel_w_rec,
            )

        try:
            install_dt = datetime.strptime(self.data.get("install_date", ""), "%Y-%m-%d")
            active_days = max(0.0, (now - install_dt).total_seconds() / 86400)
        except Exception:
            active_days = 0.0
        self.data["_advisor_days"] = round(active_days, 2)

        profile_weight = 0.0
        if active_days >= 14:
            profile_weight = 1.0
        elif active_days >= 7:
            profile_weight = (active_days - 7) / 7

        all_profile_vals = [v * 1000 for row in self._profile for v in row if v > 0]
        conservative_w = (sum(all_profile_vals) / len(all_profile_vals)
                          if all_profile_vals else 350.0)

        # Victron-ESS-stijl: de huisreserve is simpelweg de geconfigureerde
        # min_soc, geen forecast meer (zie handle_p1_update voor de nieuwe,
        # onvoorwaardelijke eigenverbruik-ontlaadregel die hier nu op steunt).
        self.data["_house_reserve_soc"] = round(float(self._config.get("min_soc", 10.0)), 1)

        day_of_week_load = now_local.weekday()
        load_forecast_w = []
        for offset_load in range(24):
            hour_load = (now_local.hour + offset_load) % 24
            profiel_w_load = self._profile[day_of_week_load][hour_load] * 1000
            if profiel_w_load < 1.0:
                profiel_w_load = conservative_w * 1.2 if 7 <= hour_load < 22 else conservative_w * 0.6
            load_forecast_w.append(round(profiel_w_load, 1))
        self.data["verbruik_forecast_w"] = load_forecast_w

        mode = self.data["mode"]
        if mode == MODE_AUTO:
            price_forecast = self._parse_price_forecast()
            self.data["_price_forecast"] = price_forecast
            spread_prices = [e.get("price_eur", 0) for e in price_forecast] if price_forecast else [self.data["_price_now"]]
            day_spread_now = (max(spread_prices) - min(spread_prices)) if spread_prices else 0.0
            spread_scale_now = 0.0
            if day_spread_now > PRICE_SPREAD_MIN_EUR:
                spread_scale_now = min(1.0, (day_spread_now - PRICE_SPREAD_MIN_EUR) / (PRICE_SPREAD_MAX_EUR - PRICE_SPREAD_MIN_EUR))
            self.data["_arbitrage_depth_pct"] = spread_scale_now * PRICE_SPREAD_MAX_DEPTH_PCT
            self.data["day_spread_eur"] = round(day_spread_now, 4)
            self.data["arbitrage_actief"] = spread_scale_now > 0.0

            now_utc_check = now_local.astimezone(timezone.utc)
            # Elk uur opnieuw, zodat nieuwe prijzen en de echte SoC meetellen.
            plan_needs_rebuild = (
                not self._plan or not self._plan_entry_at(now_utc_check)
                or self._last_plan_hour != now_local.hour
            )
            if plan_needs_rebuild and not self._dp_building:
                await self._build_plan_dp(now_local, price_forecast, profile_weight=profile_weight)
                self._last_plan_hour = now_local.hour
                self.data["_plan_full"] = self._plan
                self.data["plan_savings_24h"] = self._estimated_savings_24h(self._plan)
            current_plan = self._plan_entry_at(now_utc_check)
            next_plan = self._plan_entry_at(now_utc_check + timedelta(hours=self._plan_step_hours or 1.0))

            base_action = current_plan.get("action", "N.v.t.")
            self.data["plan_soc_target"] = current_plan.get("target_soc", self.data["soc"])
            self.data["plan_next_action"] = next_plan.get("action", "N.v.t.")

            if self.data.get("peak_shaving_actief") and ("Vasthouden" in base_action or base_action == "N.v.t."):
                # Plan adviseert vasthouden (of ontbreekt), maar de fallback-
                # regel ontlaadt toch voor eigenverbruik (plan ontbreekt/verlopen,
                # of het huis importeert meer dan de DP voor deze stap verwachtte).
                self.data["plan_action"] = f"{base_action} + Eigenverbruik actief"
            else:
                self.data["plan_action"] = base_action

            if not current_plan:
                layer = (
                    "Laag 3 (volledig)" if active_days >= 14 else
                    f"Laag 2 ({profile_weight*100:.0f}% profiel)" if active_days >= 7 else
                    "Laag 1 (prijsarbitrage)"
                )
                self.data["plan_action"] = f"Plan bouwen... [{layer}]"

        # "savings" zelf wordt nu elke snelle cyclus netto herberekend in
        # handle_p1_update (zelfverbruik + verkoop - netladen-kosten -
        # verwarmingskosten) -- hier alleen nog de afgeleide ROI/jaarschatting.
        system_cost = self._config.get("system_cost_euro", 15000.0)
        self.data["roi_perc"] = (
            (self.data["savings"] / system_cost) * 100 if system_cost > 0 else 0.0
        )

        active_min_soc = float(self._config.get("min_soc", 10.0))
        restcap = max(0.0, (self.data["soc"] - active_min_soc) / 100 * self._usable_kwh)
        self.data["restcapaciteit_kwh"] = round(restcap, 3)

        days_active = max(1.0, active_days)
        self.data["savings_per_year"] = round(
            (self.data["savings"] / days_active) * 365, 2
        )

        p_net_real = sum(p_net_phases)
        p_import = max(0.0, p_net_real)
        gross_consumption = max(0.001, p_import) / 1000
        s_bat = max(0.0, self.data.get("solar_to_bat", 0.0))
        s_grid = max(0.0, self.data.get("solar_to_grid", 0.0))
        solar_generated = (s_bat + s_grid) / 1000
        if solar_generated > 0.001:
            self.data["self_consumption"] = round(
                min(100.0, (s_bat / max(s_bat + s_grid, 0.001)) * 100), 1
            )
        if gross_consumption > 0:
            self.data["autarky"] = round(
                min(100.0, (solar_generated / gross_consumption) * 100), 1
            )

        if (now - self._last_profile_save).total_seconds() >= PROFILE_SAVE_INTERVAL_S:
            self._last_profile_save = now
            await self._async_save_profile()

        for cb in self._listeners:
            try:
                cb()
            except Exception:
                pass

class BatterySensor(SensorEntity):
    def __init__(self, coordinator, name_suffix, data_key, unit, device_class, enabled: bool = True, entity_category: EntityCategory | None = None):
        self._coordinator = coordinator
        self._attr_name = f"BatteryLabs {name_suffix}"
        self._data_key = data_key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_entity_category = entity_category
        is_counter = data_key in (
            "energy_in", "energy_out", "batterij_verwarming_energie_kwh",
            "energy_charged_solar_kwh", "energy_charged_grid_kwh",
            "energy_discharged_self_kwh", "energy_discharged_sold_kwh",
        )
        is_total = data_key in (
            "savings", "plan_savings_24h", "savings_per_year", "roi_perc",
            "savings_today_eur", "savings_month_eur",
        )
        if is_counter:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        elif is_total or device_class == SensorDeviceClass.MONETARY:
            self._attr_state_class = SensorStateClass.TOTAL
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_unique_id = f"bl_{data_key}_{coordinator._entry_id}"
        self._attr_should_poll = False
        self._attr_entity_registry_enabled_default = enabled

    async def async_added_to_hass(self):
        self._coordinator.register_listener(self._on_update)

    def _on_update(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        val = self._coordinator.data.get(self._data_key, 0)
        return round(val, 2) if isinstance(val, (int, float)) else val

    @property
    def extra_state_attributes(self) -> dict:
        return _build_attributes(self._coordinator, self._data_key)

    @property
    def device_info(self):
        return _device_info(self._coordinator)


class BatteryTextSensor(SensorEntity):
    def __init__(self, coordinator, name_suffix, data_key, icon, enabled: bool = True):
        self._coordinator = coordinator
        self._attr_name = f"BatteryLabs {name_suffix}"
        self._data_key = data_key
        self._attr_icon = icon
        self._attr_unique_id = f"bl_txt_{data_key}_{coordinator._entry_id}"
        self._attr_should_poll = False
        self._attr_entity_registry_enabled_default = enabled

    async def async_added_to_hass(self):
        self._coordinator.register_listener(self._on_update)

    def _on_update(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        value = self._coordinator.data.get(self._data_key, "N.v.t.")
        # HA rejects states longer than 255 characters: the state falls back
        # to unknown and an error is logged on every update. Truncate the
        # state; the full text stays available in the volledige_tekst
        # attribute below.
        if isinstance(value, str) and len(value) > 255:
            return value[:254] + "…"
        return value

    @property
    def extra_state_attributes(self) -> dict:
        attrs = _build_attributes(self._coordinator, self._data_key)
        value = self._coordinator.data.get(self._data_key)
        if isinstance(value, str) and len(value) > 255:
            attrs = {**(attrs or {}), "volledige_tekst": value}
        return attrs

    @property
    def device_info(self):
        return _device_info(self._coordinator)


class BatteryStatusSensor(SensorEntity):
    def __init__(self, coordinator):
        self._coordinator = coordinator
        self._attr_name = "BatteryLabs Systeem Status"
        self._attr_unique_id = f"bl_status_{coordinator._entry_id}"
        self._attr_should_poll = False

    async def async_added_to_hass(self):
        self._coordinator.register_listener(self._on_update)

    def _on_update(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._coordinator.data.get("status", "Standby")

    @property
    def extra_state_attributes(self) -> dict:
        c = self._coordinator
        ad = c.data.get("_advisor_days", 0.0)
        pw = 0.0
        if ad >= 14: pw = 100.0
        elif ad >= 7: pw = (ad - 7) / 7 * 100
        return {
            "batterij_model": c._bat_profile.model,
            "inverter_model": c._inv_profile.model,
            "aantal_modules": c._modules,
            "capaciteit_kwh": round(c._cap_kwh, 2),
            "bruikbaar_kwh": round(c._usable_kwh, 2),
            "actieve_modus": c.data.get("mode"),
            "active_days": round(ad, 1),
            "profile_weight_pct": round(pw, 0),
            "optimizer_laag": (
                "Laag 3 (volledig)" if ad >= 14 else
                f"Laag 2 ({pw:.0f}% profiel)" if ad >= 7 else
                "Laag 1 (prijsarbitrage)"
            ),
            "eigenverbruik_ontlading_actief": c.data.get("peak_shaving_actief", False),
            "dp_reserve_floor_soc_pct": c.data.get("dp_reserve_floor_soc", DP_RESERVE_FLOOR_SOC_DEFAULT),
            "arbitrage_actief": c.data.get("arbitrage_actief", False),
            "dagspread_eur": c.data.get("day_spread_eur", 0.0),
            "laatste_update_gat_s": c.data.get("_last_update_gap_s", 0.0),
            "aantal_update_gaten": c.data.get("_update_gaps_count", 0),
        }

    @property
    def device_info(self):
        return _device_info(self._coordinator)


class BatteryInverterStatusSensor(SensorEntity):
    def __init__(self, coordinator, phase, data_key, enabled: bool = True, entity_category: EntityCategory | None = None):
        self._coordinator = coordinator
        self._attr_name = f"BatteryLabs Inverter {phase} Status"
        self._attr_unique_id = f"bl_stat_{phase}_{coordinator._entry_id}"
        self._data_key = data_key
        self._phase_idx = int(phase[1]) - 1
        self._attr_should_poll = False
        self._attr_entity_registry_enabled_default = enabled
        self._attr_entity_category = entity_category

    async def async_added_to_hass(self):
        self._coordinator.register_listener(self._on_update)

    def _on_update(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._coordinator.data.get(self._data_key, "Standby")

    @property
    def extra_state_attributes(self) -> dict:
        c = self._coordinator
        p_key = f"p{self._phase_idx + 1}"
        t_key = f"t_inv{self._phase_idx + 1}"
        inv = c._inv_profile
        p = c.data.get(p_key, 0.0)
        t = c.data.get(t_key, 25.0)
        return {
            "inverter_model": inv.model,
            "vermogen_w": round(p, 1),
            "temperatuur_c": c.data.get(t_key),
            "max_vermogen_continu_w": inv.power_at_temp(t),
            "derotering_factor": round(inv.power_at_temp(t) / inv.power_cont_25c_w, 3),
            "rendement_huidig": round(inv.efficiency_at_load(abs(p)), 3),
            "nullast_vermogen_w": inv.no_load_power_w,
        }

    @property
    def device_info(self):
        return _device_info(self._coordinator)


class BatteryProfileSensor(SensorEntity):
    def __init__(self, coordinator):
        self._coordinator = coordinator
        self._attr_name = "BatteryLabs Leerprofiel Voortgang"
        self._attr_native_unit_of_measurement = PERCENTAGE
        self._attr_icon = "mdi:brain"
        self._attr_unique_id = f"bl_profile_{coordinator._entry_id}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_should_poll = False

    async def async_added_to_hass(self):
        self._coordinator.register_listener(self._on_update)

    def _on_update(self):
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._coordinator.data.get("profile_pct", 0.0)

    @property
    def extra_state_attributes(self) -> dict:
        c = self._coordinator
        ad = c.data.get("_advisor_days", 0.0)
        pw = 0.0
        if ad >= 14: pw = 100.0
        elif ad >= 7: pw = (ad - 7) / 7 * 100
        return {
            "status": c.data.get("profile_status"),
            "slots_gevuld": c.data.get("profile_slots_filled"),
            "slots_totaal": PROFILE_SLOTS_TOTAL,
            "dagen_tot_volgende_drempel": c.data.get("profile_days_to_next"),
            "actieve_dagen": round(ad, 1),
            "optimizer_laag": (
                "Laag 3 (volledig)" if ad >= 14 else
                f"Laag 2 ({pw:.0f}% profiel)" if ad >= 7 else
                "Laag 1 (prijsarbitrage)"
            ),
            "drempel_beperkt_actief_weken": PROFILE_WEEKS_ACTIVE,
            "drempel_betrouwbaar_weken": PROFILE_WEEKS_RELIABLE,
            "laatste_reset": c.data.get("profile_last_reset"),
            "ema_alpha": PROFILE_EMA_ALPHA,
        }

    @property
    def device_info(self):
        return _device_info(self._coordinator)


def _device_info(coordinator) -> dict:
    return {
        "identifiers": {(DOMAIN, coordinator._entry_id)},
        "name": "BatteryLabs Systeem",
        "manufacturer": "BatteryLabs",
        "model": "Smart 3-Phase Simulator",
        "sw_version": "6.0.0",
    }


def _plan_to_hourly_array(coordinator, now_utc, field, fallback):
    result = []
    base = now_utc.replace(minute=0, second=0, microsecond=0)
    for offset in range(24):
        entry = coordinator._plan_entry_at(base + timedelta(hours=offset))
        result.append(entry.get(field, fallback) if entry else fallback)
    return result


def _find_peak_hour(plan: dict, kind: str) -> str:
    if not plan:
        return "onbekend"
    if kind == "expensive":
        ts = max(plan.keys(), key=lambda k: plan[k].get("price_eur", 0))
    else:
        ts = min(plan.keys(), key=lambda k: plan[k].get("price_eur", 0))
    if hasattr(ts, "astimezone"):
        return ts.astimezone().strftime("%H:%M")


def _build_attributes(coordinator, data_key: str) -> dict:
    c = coordinator
    d = c.data
    bat = c._bat_profile
    inv = c._inv_profile

    if data_key == "soc":
        t_bat = d.get("t_bat", 25.0)
        return {
            "batterij_model": bat.model,
            "aantal_modules": c._modules,
            "capaciteit_kwh": round(c._cap_kwh, 2),
            "bruikbaar_kwh": round(c._usable_kwh, 2),
            "temp_correctie_factor": round(bat.capacity_factor_at_temp(t_bat), 3),
            "effectieve_capaciteit_kwh": round(c._cap_wh * bat.capacity_factor_at_temp(t_bat) / 1000, 2),
            "dod_limiet_pct": round(bat.dod_max * 100, 1),
            "min_soc_pct": c._config.get("min_soc", 10.0),
            "ocv_spanning_v": round(bat.voltage_at_soc(d.get("soc", 50.0) / 100), 2),
        }

    if data_key in ("p_total", "p1", "p2", "p3"):
        phase_map = {"p_total": None, "p1": 1, "p2": 2, "p3": 3}
        phase = phase_map[data_key]
        p = d.get(data_key, 0.0)
        t_inv = d.get(f"t_inv{phase}", 25.0) if phase else max(
            d.get("t_inv1", 25.0), d.get("t_inv2", 25.0), d.get("t_inv3", 25.0)
        )
        return {
            "inverter_model": inv.model,
            "max_vermogen_continu_w": round(inv.power_at_temp(t_inv) * (3 if not phase else 1), 1),
            "derotering_factor": round(inv.power_at_temp(t_inv) / inv.power_cont_25c_w, 3),
            "rendement_huidig": round(inv.efficiency_at_load(abs(p)), 3),
            "batterij_max_laad_w": round(bat.max_charge_power_w(c._modules, d.get("t_bat", 25.0), d.get("soc", 50.0)), 1),
            "batterij_max_ontlaad_w": round(bat.max_discharge_power_w(c._modules, d.get("t_bat", 25.0)), 1),
        }

    if data_key == "v_dc":
        return {
            "batterij_model": bat.model,
            "nominale_spanning_v": bat.nominal_voltage_v,
            "min_spanning_ontladen_v": bat.voltage_discharge_min_v,
            "max_spanning_laden_v": bat.voltage_charge_max_v,
            "absorptie_spanning_v": inv.charge_voltage_absorption_v,
            "float_spanning_v": inv.charge_voltage_float_v,
        }

    if data_key == "i_dc":
        return {
            "aanbevolen_stroom_a": bat.current_recommended_a * c._modules,
            "max_stroom_15min_a": bat.current_max_15min_a * c._modules,
            "piekstroom_15s_a": bat.current_peak_15s_a * c._modules,
        }

    if data_key == "soh":
        return {
            "batterij_model": bat.model,
            "cycluslevensduur": bat.cycle_life,
            "ontwerplengte_jaren": bat.design_life_years,
            "cycli_tot_nu": round(d.get("cycles", 0.0), 2),
            "verwachte_resterende_cycli": max(0, round(bat.cycle_life - d.get("cycles", 0.0))),
            "soh_drempel_warning_pct": SOH_WARNING_THRESHOLD,
            "degradatie_rate_pct_per_maand": d.get("soh_degradation_rate", 0.0),
        }

    if data_key == "cycles":
        return {
            "cycluslevensduur_totaal": bat.cycle_life,
            "resterende_cycli": max(0, round(bat.cycle_life - d.get("cycles", 0.0))),
            "rte_pct": d.get("rte", 100.0),
            "energie_in_kwh": round(d.get("energy_in", 0.0), 3),
            "energie_uit_kwh": round(d.get("energy_out", 0.0), 3),
        }

    if data_key == "savings":
        system_cost = c._config.get("system_cost_euro", 15000.0)
        savings = d.get("savings", 0.0)
        energy_out = d.get("energy_out", 0.0)
        if savings > 0.01 and energy_out > 0:
            avg_price_per_kwh = savings / energy_out
            kwh_needed = system_cost / avg_price_per_kwh if avg_price_per_kwh > 0 else 0
            pct_done = (energy_out / kwh_needed * 100) if kwh_needed > 0 else 0
        else:
            pct_done = 0.0
        return {
            "systeem_kostprijs_euro": system_cost,
            "roi_pct": round(d.get("roi_perc", 0.0), 2),
            "totaal_ontladen_kwh": round(d.get("energy_out", 0.0), 3),
            "gemiddelde_prijs_bij_ontladen": round(
                savings / max(d.get("energy_out", 0.001), 0.001), 4
            ),
            "break_even_voortgang_pct": round(pct_done, 1),
            "verwachte_jaarlijkse_besparing_euro": d.get("savings_per_year", 0.0),
            "installatie_datum": d.get("install_date", "onbekend"),
        }

    if data_key == "savings_per_year":
        savings = d.get("savings", 0.0)
        install_date = d.get("install_date", "onbekend")
        try:
            from datetime import datetime as _dt
            install_dt = _dt.strptime(install_date, "%Y-%m-%d")
            days_active = max(1.0, (_dt.now() - install_dt).total_seconds() / 86400)
        except Exception:
            days_active = 1.0
        return {
            "basis": "Huidige besparingssnelheid × 365 dagen",
            "totale_besparing_tot_nu_euro": round(savings, 4),
            "actief_sinds": install_date,
            "actieve_dagen": round(days_active, 1),
            "besparing_per_dag_euro": round(savings / max(days_active, 1), 4),
            "nauwkeurigheid": (
                "Laag (< 7 dagen data)" if days_active < 7
                else "Matig (< 30 dagen data)" if days_active < 30
                else "Goed (30+ dagen data)"
            ),
        }

    if data_key == "t_bat":
        t = d.get("t_bat", 20.0)
        return {
            "batterij_model": bat.model,
            "min_laad_temp_c": bat.temp_charge_min_c,
            "max_laad_temp_c": bat.temp_charge_max_c,
            "min_ontlaad_temp_c": bat.temp_discharge_min_c,
            "max_ontlaad_temp_c": bat.temp_discharge_max_c,
            "warning_drempel_hoog_c": TEMP_BAT_WARNING_HIGH,
            "caution_drempel_laag_c": TEMP_BAT_CAUTION_LOW,
            "laden_toegestaan": t >= bat.temp_charge_min_c,
            "ontladen_toegestaan": t >= bat.temp_discharge_min_c,
        }

    if data_key == "health_msg":
        return {
            "t_bat_c": d.get("t_bat"),
            "soc_pct": round(d.get("soc", 0.0), 1),
            "soh_pct": round(d.get("soh", 100.0), 1),
            "temp_warning_hoog_c": TEMP_BAT_WARNING_HIGH,
            "temp_caution_laag_c": TEMP_BAT_CAUTION_LOW,
            "soh_warning_drempel_pct": SOH_WARNING_THRESHOLD,
        }

    if data_key in ("plan_action", "plan_next_action"):
        now_utc = datetime.now(timezone.utc)
        plan = d.get("_plan_full", {})
        entry = c._plan_entry_at(now_utc)
        reden = entry.get("reason", "")
        return {
            "reden": reden,
            "prijs_huidig_uur_eur": entry.get("price_eur", d.get("_price_now", 0.0)),
            "duurste_uur_vandaag": _find_peak_hour(plan, "expensive"),
            "goedkoopste_uur_vandaag": _find_peak_hour(plan, "cheap"),
            "plan_actief": bool(plan),
            "sustainability_score": entry.get("sustainability", 0),
            "plan_stap_minuten": round((c._plan_step_hours or 1.0) * 60),
            "soc_forecast_24h": _plan_to_hourly_array(c, now_utc, "target_soc", d.get("soc", 50.0)),
            "prijs_forecast_24h": _plan_to_hourly_array(c, now_utc, "price_eur", d.get("_price_now", 0.0)),
            "verbruik_forecast_24h": d.get("verbruik_forecast_w", []),
            "pv_forecast_24h": d.get("_pv_hourly", []),
        }

    if data_key == "laad_verkoop_vensters":
        return {"blokken": c._plan_blocks(), "per_uur": c._plan_hours()}

    if data_key == "plan_soc_target":
        return {
            "profiel_voortgang_pct": d.get("profile_pct", 0.0),
            "profiel_status": d.get("profile_status"),
            "min_soc_pct": c._config.get("min_soc", 10.0),
            "dp_reserve_floor_soc_pct": d.get("dp_reserve_floor_soc", DP_RESERVE_FLOOR_SOC_DEFAULT),
        }

    if data_key == "_arbitrage_depth_pct":
        return {
            "arbitrage_actief": d.get("arbitrage_actief", False),
            "dagspread_eur": d.get("day_spread_eur", 0.0),
            "drempel_min_eur": PRICE_SPREAD_MIN_EUR,
            "drempel_max_eur": PRICE_SPREAD_MAX_EUR,
            "max_diepte_pct": PRICE_SPREAD_MAX_DEPTH_PCT,
        }

    if data_key == "day_spread_eur":
        return {
            "arbitrage_actief": d.get("arbitrage_actief", False),
            "arbitrage_diepte_pct": d.get("_arbitrage_depth_pct", 0.0),
            "drempel_min_eur": PRICE_SPREAD_MIN_EUR,
            "drempel_max_eur": PRICE_SPREAD_MAX_EUR,
        }

    if data_key == "pv_forecast_today_kwh":
        pv_hourly = d.get("_pv_hourly", [])
        return {
            "pv_aanwezig": c._config.get("pv_present", False),
            "forecast_sensor": c._config.get("solar_forecast_sensor", ""),
            "uurverdeling_wh": [round(v, 1) for v in pv_hourly],
            "piek_uur": (
                pv_hourly.index(max(pv_hourly)) if pv_hourly and max(pv_hourly) > 0 else None
            ),
        }

    if data_key == "plan_savings_24h":
        return {
            "basis": "Netkosten zonder batterij min netkosten met batterij, volgens het plan",
            "plan_stappen": len(c._plan),
            "profiel_betrouwbaar": d.get("profile_pct", 0) >= 100,
        }

    return {}
