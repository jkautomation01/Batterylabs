"""Constants voor de BatteryLabs 3-Phase integratie."""

DOMAIN = "sim_3phase_battery"

# ---------------------------------------------------------------------------
# Persistentie
# ---------------------------------------------------------------------------
SAVE_INTERVAL_S = 600               # Seconden tussen state-saves
PROFILE_SAVE_INTERVAL_S = 1800      # Seconden tussen profiel-saves (30 min)

# ---------------------------------------------------------------------------
# Leerproces drempelwaarden
# ---------------------------------------------------------------------------
PROFILE_SLOTS_TOTAL = 168           # 7 dagen × 24 uur

# Unieke kalenderdagen per slot voor drempelwaarden
PROFILE_THRESHOLD_ACTIVE = 14       # 2 weken
PROFILE_THRESHOLD_RELIABLE = 28     # 4 weken

PROFILE_WEEKS_ACTIVE = 2
PROFILE_WEEKS_RELIABLE = 4
# Max bewaarde unieke dagen per slot — begrenst groei van het profiel-JSON
PROFILE_DAYS_CAP = 35

# EMA-smoothingsfactor voor profielupdate
PROFILE_EMA_ALPHA = 0.1

# ---------------------------------------------------------------------------
# Prijzen (Zonneplan forecast)
# ---------------------------------------------------------------------------
ZONNEPLAN_PRICE_DIVISOR = 10_000_000  # millionths van euro per kWh
PRICE_NEGATIVE_THRESHOLD = 0.0

# Hoofdzekering-bescherming: laadvermogen wordt begrensd zodat huislast +
# batterijlading per fase nooit boven dit percentage van de zekeringswaarde komt.
FUSE_AMPERE_DEFAULT = 25.0
FUSE_SAFETY_PCT_DEFAULT = 90.0
GRID_VOLTAGE_V = 230.0

# Batterijverwarming: houdt celtemperatuur boven de laadgrens in de winter.
# Zit in direct contact met de cellen, dus ontlaadt de batterij zelf (telt
# mee in SoC/vermogen/slijtage) i.p.v. los huisverbruik te zijn.
BATTERY_HEATER_POWER_W = 100.0
BATTERY_HEATER_SETPOINT_C = 5.0
BATTERY_HEATER_HYSTERESIS_C = 2.0
# Thermische koppeling van het verwarmingselement op de celtemperatuur, in
# °C/W. Fors sterker dan de generieke 0.008 voor incidentele ontlaadverliezen
# (die zich door het hele pakket moeten verspreiden) omdat dit element
# rechtstreeks tegen de cellen zit.
BATTERY_HEATER_THERMAL_GAIN_C_PER_W = 0.05

# Spread-arbitrage: verschil tussen duurste en goedkoopste uur van de dag.
# Onder de drempel is arbitrage de cyclus-slijtage niet waard -> vasthouden.
# Boven de drempel schaalt de laad/ontlaaddiepte mee tot de max-spread,
# waarna volledige diepte (25%) wordt toegepast.
PRICE_SPREAD_MIN_EUR = 0.08          # Onder dit verschil: geen arbitrage
PRICE_SPREAD_MAX_EUR = 0.30          # Vanaf dit verschil: volledige diepte
PRICE_SPREAD_MAX_DEPTH_PCT = 25.0    # Max SoC-verandering per uur bij volledige diepte

# Terugleveringstarief: verrekent PV-overschot dat de batterij niet opvangt.
# Nodig zodra saldering wegvalt en export minder oplevert dan afname kost.
FEED_IN_MODE_FIXED = "fixed"
FEED_IN_MODE_SENSOR = "sensor"
FEED_IN_MODE_ZONNEBONUS = "zonnebonus"
FEED_IN_TARIFF_DEFAULT_EUR = 0.00

# Zonneplan Zonnebonus: 10% opslag op (kale marktprijs + inkoopvergoeding),
# alleen tussen zonsopkomst en zonsondergang en alleen als dat positief is.
# De kale marktprijs is niet los beschikbaar in de Zonneplan/ANWB-sensoren --
# die geven alleen de all-in koopprijs -- en wordt dus afgeleid door btw,
# energiebelasting en inkoopkosten (afname) eraf te halen.
ZONNEBONUS_SURCHARGE_EUR = 0.02
ZONNEBONUS_PCT = 10.0
MARKET_PRICE_MARKUP_DEFAULT_EUR = 0.17
VAT_PCT_DEFAULT = 21.0

# ---------------------------------------------------------------------------
# Optimizer
# ---------------------------------------------------------------------------
SOLAR_GAUSS_PEAK_HOUR = 13.0
SOLAR_GAUSS_SIGMA = 3.0

# ---------------------------------------------------------------------------
# Hardware limieten
# ---------------------------------------------------------------------------
DC_VOLTAGE_MIN = 44.5
POWER_ACTIVE_THRESHOLD_W = 5.0
SOLAR_SURPLUS_PHASE_THRESHOLD_W = 10.0
# Een echte hybride omvormer reageert al binnen een paar AC-cycli; dit getal
# dient vooral om P1-ruis niet 1-op-1 door te laten, niet om hardware na te bootsen.
CHARGE_RAMP_W_PER_S = 4000.0
INV_THERMAL_RESISTANCE = 110.0

# Vloer-verhoger bovenop min_soc, gebruikt door de DP-/greedy-planner (niet
# door live dispatch) -- historisch de "peak_shaving_min_soc"-sleutel, maar
# die losse peak-shaving-dispatch is vervallen; deze vloer-rol bleef wel
# nodig en is hernoemd naar dp_reserve_floor_soc.
DP_RESERVE_FLOOR_SOC_DEFAULT = 15.0

# Boven deze tussenpoos tussen twee P1-updates (bv. na een HA-herstart) wordt
# de boekhoudkundige dt wel op 5s geclipt (voorkomt een gefantaseerde
# energie-sprong), maar wordt het gat zichtbaar gelogd/geteld i.p.v. stil
# genegeerd.
UPDATE_GAP_WARNING_THRESHOLD_S = 30.0

# ---------------------------------------------------------------------------
# Degradatie & Health
# ---------------------------------------------------------------------------
SOH_WARNING_THRESHOLD = 80.0
TEMP_BAT_WARNING_HIGH = 45.0
TEMP_BAT_CAUTION_LOW = 5.0

# ---------------------------------------------------------------------------
# Modi
# ---------------------------------------------------------------------------
MODE_AUTO = "Automatisch"
MODE_SELF_CONSUME_ONLY = "Eigenverbruik"
MODE_DISCHARGE_ONLY = "Alleen Ontladen / Verkopen"
MODE_FORCE_CHARGE = "Noodlading (Volladen)"
MODE_HOLD = "Vasthouden"
ALL_MODES = [MODE_AUTO, MODE_SELF_CONSUME_ONLY, MODE_DISCHARGE_ONLY, MODE_FORCE_CHARGE, MODE_HOLD]

# Extra SoC-marge boven min_soc voor handmatige eigenverbruik-modus (zelfde
# marge als de bestaande DP-fallback-vloer).
SELF_CONSUME_RESERVE_MARGIN_PCT = 2.0
# Vaste marge boven min_soc voor de verkoop-/ontlaad-vloer (discharge_only en
# DISCHARGE_SELL), gecombineerd met sell_reserve_soc via max().
SELL_RESERVE_MIN_SOC_MARGIN_PCT = 10.0

# ---------------------------------------------------------------------------
# EV / auto-opladen
# ---------------------------------------------------------------------------
# Verwacht laadvermogen tijdens een door Tesla Smart Charging geselecteerd
# uur, gebruikt om dat uur uit house_load_kwh te halen (zie _build_plan_dp).
# 0 = forecast-nudge uitgeschakeld (standaard, geen EV geconfigureerd).
EV_MAX_CHARGE_POWER_KW_DEFAULT = 0.0

# ---------------------------------------------------------------------------
# Voortgangsstatus labels
# ---------------------------------------------------------------------------
PROFILE_STATUS_LEARNING = "Leren"
PROFILE_STATUS_ACTIVE_LIMITED = "Actief (beperkte data)"
PROFILE_STATUS_ACTIVE_RELIABLE = "Actief (betrouwbaar)"

