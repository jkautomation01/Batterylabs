# ⚡ BatteryLabs 3-Phase
### The smartest virtual battery for your Home Assistant

**Imagine:** you have solar panels, a dynamic energy contract with Zonneplan, and every day you wonder — should I charge now, or wait for a cheaper rate? Should I sell my solar surplus back, or save it for the evening peak? And what would I actually save if I installed a home battery?

**BatteryLabs 3-Phase gives you the answer.** Not as a spreadsheet, not as a rough estimate — but as a fully-fledged, running simulation in Home Assistant that thinks along with your energy usage every 5 seconds.

---

## What exactly does it do?

BatteryLabs simulates a **physical home battery system made up of Victron MultiPlus-II inverters and Pylontech lithium batteries** — based on real datasheet values. The integration reads your P1 meter, factors in current and forecast energy prices, and calculates in real time what a battery would do if one were installed.

The result: a focused set of entities in your Home Assistant — modeled after what a real commercial battery/inverter app would show — that tell you exactly how your system is performing, how much you're saving, and what it's doing right now. The full simulation (hardware physics, price optimization, learning) keeps running underneath regardless of how many entities are exposed.

**No battery required to get started.** Simulate first, invest later based on real data.

---

## Why BatteryLabs is different

Most energy plugins just count kWh and stop there. BatteryLabs goes further:

**🔬 Real hardware, real physics**
The simulation is based on the official datasheets from Victron and Pylontech. The inverter derates at high temperatures. The battery loses capacity in the cold. Efficiency isn't a fixed 95% but a quadratic curve — because an inverter simply performs differently at 10% load than at full power. This makes the simulation feel like a real installation.

**🧠 A battery that learns**
The integration builds a profile of your consumption pattern over 2 to 4 weeks. Daily routines, weekend behavior, morning peaks and evening peaks — it learns them all. From that point on, the battery no longer reacts purely to the P1 meter, but **proactively anticipates what's coming**. On top of that, a forecast-learning layer compares its own PV and consumption predictions against what actually happened each hour, and keeps correcting itself.

**📈 Price optimization based on real tariff data**
With a Zonneplan dynamic contract, the integration knows energy prices for the next 48 hours. Cheap hours (night, midday sun), expensive hours (morning and evening peaks) — the system automatically plans when to charge, when to discharge, and when to hold the charge for when it's really needed. Even **negative prices** are recognized: if the grid pays you to consume electricity, the battery charges.

**☀️ Sun-aware planning**
Via the forecast.solar integration, the system knows how much production is expected tomorrow. Little sun? Then it charges a buffer overnight at a cheap rate. Lots of sun? Then nothing needs to happen — the battery fills itself during the day.

**💶 ROI you can track**
Every euro the simulation saves is tracked. You can see live how much you've saved so far, what the average energy price was when discharging, and when a real battery installation would have paid for itself.

---

## Hardware being simulated

### Inverter — Victron MultiPlus-II 48V

| Model | Continuous power | Charge current | Max. efficiency |
|---|---|---|---|
| MultiPlus-II 48/3000 | 2400W / phase | 35A | 95% |
| MultiPlus-II 48/5000 | 4000W / phase | 70A | 96% |
| MultiPlus-II 48/8000 | 6400W / phase | 110A | 95% |
| MultiPlus-II 48/10000 | 8000W / phase | 140A | 96% |
| MultiPlus-II 48/15000 | 12000W / phase | 200A | 95% |

The simulation uses **one unit per phase** — a standard 3-phase setup. All power limits, thermal derating, and efficiency calculations come directly from the official Victron datasheet.

### Battery — Pylontech US series (LFP)

| Model | Capacity | Usable | Cycle life |
|---|---|---|---|
| US2000C | 2.4 kWh | 2.28 kWh | >8,000 cycles |
| US3000C | 3.55 kWh | 3.37 kWh | >8,000 cycles |
| US5000 | 4.8 kWh | 4.56 kWh | >8,000 cycles |

Configurable from 1 to 16 modules in parallel — from 2.4 kWh to 76.8 kWh. The simulation models the **flat LFP voltage profile** (the characteristic plateau of lithium iron phosphate), temperature correction on capacity, and degradation based on depth of discharge.

---

## The five modes

BatteryLabs works like a real battery-plus-inverter product: one always-on automatic mode, plus four direct manual overrides for when you want to take the planner out of the loop temporarily.

### ⚡ Automatisch (Automatic)
The normal, always-on mode. Combines your consumption profile, PV production forecast, and (if configured) hourly price data into a continuously-updated **optimal plan**, computed by the dynamic-programming optimizer. As of 6.0.0, that plan is the single source of truth: the live dispatch loop (which runs every few seconds on your P1 data) simply executes whatever the plan says for the current step — charge from the grid, discharge to sell, cover self-consumption, or hold — there's no separate live decision logic anymore. Solar surplus is the one exception and always takes priority: charging on free PV production happens regardless of what the plan says. Self-consumption discharge is phase-saldering-aware — it only discharges on phases that are actually importing, in proportion to their share of the total import, never past that phase's own inverter limit. Selling (the DP's most expensive block) now respects a hard reserve floor — `max(min_soc + 10%, sell_reserve_soc)` — as a guard against SoC drift versus the planned trajectory. While the learning profile is still young (first 2 weeks), planning leans more on simple price arbitrage; it automatically leans more heavily on your learned consumption pattern as more data comes in, and is fully reliable after 4 weeks. You can track progress via the *Learning Profile Progress* sensor.

### 🏠 Eigenverbruik (Self-consumption only)
Manual override: solar surplus charging plus phase-saldering-aware self-consumption discharge, same mechanics as `auto`, but the DP plan is ignored entirely — no grid charging, no deliberate selling. Discharges down to `min_soc + 2%`.

### 💶 Alleen Ontladen / Verkopen (Discharge/sell only)
Manual override: solar surplus charging plus forced full discharge (house load and export both, same as the DP's `DISCHARGE_SELL` behavior) down to `max(min_soc + 10%, sell_reserve_soc)`. No grid charging, and not price-gated — you've already decided to sell.

### 🔋 Noodlading (Volladen) — Force charge
The battery charges to 100% as fast as possible. Handy for when a power outage is expected, or if you manually want to build up a full charge. Switch back to Automatisch when you're done.

### ⏸ Vasthouden (Hold)
Freezes charging and discharging completely — including solar surplus, the one thing every other mode always lets through. Only the always-on safety layer (fuse protection, battery heater, dt-gap transparency) keeps running.

---

## Installation

### Requirements
- Home Assistant (Core 2024.1 or newer)
- P1 meter integration with sensors for import and export per phase (L1, L2, L3)
- A temperature sensor (outdoor or indoor — for thermal simulation)
- An electricity price sensor (e.g. from the Zonneplan or ENTSO-E integration)

### Step 1 — Place the files

Copy the `sim_3phase_battery` folder to your Home Assistant configuration directory:

```
/config/custom_components/sim_3phase_battery/
├── __init__.py
├── button.py
├── config_flow.py
├── const.py
├── dp_optimizer.py
├── forecast_learning.py
├── hardware_profiles.py
├── manifest.json
├── select.py
└── sensor.py
```

### Step 2 — Restart Home Assistant

Restart fully so the integration is recognized.

### Step 3 — Add the integration

Go to **Settings → Devices & Services → Add Integration** and search for *BatteryLabs 3-Phase*.

### Step 4 — Configure

A short, 4-step wizard — no hardware degree needed:

**1. Sensors**
Assign the import and export sensor for each phase (typically from your DSMR or Smart Meter integration, in kW). A temperature sensor is optional (defaults to 20°C if left out).

**2. Hardware**
- *Battery model* — choose the Pylontech model closest to your situation
- *Number of modules* — how many modules in parallel (1–16)
- *Inverter model* — choose the Victron MultiPlus-II model
- *Minimum SoC* — the lower bound for discharging (recommended: 10%)
- *System cost* — optional purchase value of the system in euros, for ROI calculation (0 = skip ROI)

**3. Energy**
- *Price sensor* — optional. If it has an hourly `forecast` attribute (tested with Zonneplan), the optimizer automatically plans on real price differences; without one, or whenever it has no usable value, the system simply uses the fixed price below
- *Fixed price* — your €/kWh rate, used whenever there's no live forecast to plan on
- *Feed-in tariff* — what unvalued solar surplus is worth, in €/kWh

**4. Solar**
- *Forecast.solar sensor* — optional. Leave empty if you have no panels; fill it in to get real hourly PV forecasts instead of the Gaussian-curve estimate

---

## Sensors & entities

After installation, all entities appear under one device: **BatteryLabs Systeem**. Only what a
sealed commercial battery/inverter product (Tesla Powerwall, Sigenergy, AlphaESS-style) would
expose is visible by default:

### Visible by default
| Entity | Description |
|---|---|
| SoC | State of charge in % — with attributes about capacity and temperature correction |
| Batterij Vermogen Totaal | Total battery power in W (positive = charging) |
| State of Health | Battery health in % — declines slowly as cycles accumulate |
| Tijd tot Leeg | At the current discharge rate: how long the charge will last |
| Tijd tot Vol | At the current charge rate: how long a full charge takes |
| Besparing Totaal | Total savings in € — with break-even progress as an attribute |
| ROI Percentage | Payback percentage based on system cost |
| Systeem Status | Charging / Discharging / Standby |
| BatteryLabs Strategie (select) | Mode control: Automatisch / Eigenverbruik / Alleen Ontladen-Verkopen / Noodlading (Volladen) / Vasthouden |

### Hidden, but still live (used by the dashboard cards)
These exist purely to back the included Lovelace cards below — they keep updating in the
background and can be unhidden via **Settings → Devices & Services → Entities** → search
"BatteryLabs" if you want them for your own dashboards or automations:

| Entity | Description |
|---|---|
| Actie Nu / Actie Reden | What the system is doing right now and why |
| Plan Actie Huidig Uur | What the optimizer plans for the current hour (incl. price/forecast attributes) |
| Plan SoC Doel | The target charge level for this hour |
| Volgende Actie | What's planned for the next hour |
| Verwachte Besparing 24h | Estimated savings from the current optimizer plan |
| PV Verwacht Vandaag | Total PV production expected today in kWh |
| Restcapaciteit | Remaining usable energy above your minimum SoC |
| Huisreserve SoC | Dynamic floor protecting household consumption from being sold off |
| Reset Leerprofiel (button) | Restarts the learning process |

### Removed entirely as of 5.0.0 / 6.0.0
Everything else from earlier versions — DC current/voltage, per-phase inverter power/temperature/
status, cycle count, round-trip efficiency, health-check text, P1/netto-P1 sim values, solar-to-
battery/grid split, forecast-learning accuracy/summary, SoH degradation rate, day-spread/arbitrage/
DP-cost diagnostics, and learning-profile progress — is **gone**, not just hidden. As of 6.0.0 the
advisor/score engine (`score_*`/`advies_*`, both v1 and v2) and the separate live-dispatch block-
search/price-classification logic are gone from the code itself, not just from the entity list —
the DP optimizer's plan is now the only thing driving dispatch (see "The two modes" above).

---

## Understanding the learning process

There's no longer a dedicated "Learning Profile Progress" entity (removed in 5.0.0, along with the
other diagnostic sensors) — the learning still happens the same way internally, it's just not
exposed as a number to watch. Roughly:

```
0% ──────── 50% ─────────────── 100%
  Learning   Active (limited)    Active (reliable)
  ~2 weeks   2–4 weeks           4+ weeks
```

While learning, the optimizer leans more on simple price arbitrage — so you don't miss out on anything. Once 50% is reached (all 168 day×hour combinations seen for at least 2 weeks), the learned consumption profile starts carrying real weight in the plan. After 4 weeks the profile is reliable enough for fully optimal planning.

**When should you reset?**
- After a major change to your daily routine
- After installing extra solar panels or other equipment
- If you move to a different home

Use the *Reset Learning Profile* button on the dashboard, or tick the reset option in the integration settings. Your savings, cycles, and SoH data are always preserved.

---

## Dashboard tips

### Minimal dashboard
For a quick overview, these four sensors are the most valuable:
1. **SoC** — as a gauge card (0–100%)
2. **Systeem Status** — as an entity card
3. **Plan Actie Huidig Uur** — as a markdown card (including the `reden`/reason attribute)
4. **Besparing Totaal** — as a statistics card

### Using attributes
Many sensors have rich attributes. You can display them in a *markdown card*:

```yaml
type: markdown
content: >
  **Why this action?**
  {{ state_attr('sensor.batterylabs_plan_actie_huidig_uur', 'reden') }}

  **Current price:** € {{ state_attr('sensor.batterylabs_plan_actie_huidig_uur', 'prijs_huidig_uur_eur') }}/kWh
  **Most expensive hour today:** {{ state_attr('sensor.batterylabs_plan_actie_huidig_uur', 'duurste_uur_vandaag') }}
```

### Automations based on the optimizer
The *Plan Action* sensor is perfect for automations:

```yaml
automation:
  - alias: "Notify on negative energy price"
    trigger:
      - platform: state
        entity_id: sensor.batterylabs_plan_actie_huidig_uur
        to: "Laden (negatieve prijs)"
    action:
      - service: notify.mobile_app
        data:
          message: "⚡ Negative electricity price! The battery is charging for free right now."
```

---

## Frequently asked questions

**Does this affect my real installation?**
No. BatteryLabs is a pure simulation — it only reads sensor data and writes to Home Assistant entities. No hardware is controlled.

**I don't have a dynamic energy contract. Does it still work?**
Yes, fully. Just leave the price-sensor field empty during setup (or fill in a sensor without an hourly forecast) and enter your fixed kWh price instead. The optimizer then plans purely on your consumption profile and PV forecast rather than hourly price differences — there's no separate "contract type" choice to make, the system detects automatically whether it has a usable price forecast and falls back to your fixed price when it doesn't. You still fully benefit from the learning process, the PV forecast, and all sensors.

**I don't have solar panels. Does it still make sense?**
Absolutely. Without PV, the integration optimizes purely based on the consumption profile and (if configured) price differences. On a dynamic contract there's typically a 30–60% difference between the cheapest and most expensive hour of the day.

**How accurate are the savings?**
Savings are calculated based on actual avoided grid import × the actual price at that moment. This is a conservative, realistic calculation — not marketing numbers.

**Can I run multiple instances?**
Yes. You can add the integration multiple times for different system configurations or to compare scenarios.

**My P1 sensors report values in W, not kW. What should I do?**
The integration expects kW. Create a `template sensor` in HA that divides the value by 1000, and assign that in the configuration.

---

## Technical details

### Files
| File | Function |
|---|---|
| `hardware_profiles.py` | Datasheet profiles for Pylontech & Victron, incl. degradation-per-cycle model and SoC-dependent charge taper |
| `sensor.py` | Coordinator, simulation logic, all sensors — live dispatch directly executes the DP plan |
| `dp_optimizer.py` | Dynamic-programming planner (wear-cost based, hour or quarter-hour resolution); each step's result also carries the dispatch mode (`CHARGE_GRID`/`DISCHARGE_SELL`/`SELF_CONSUME`/`IDLE`) that the live loop executes |
| `forecast_learning.py` | EMA self-correction of PV/consumption predictions vs. reality |
| `config_flow.py` | Configuration form (setup & edit) |
| `select.py` | Mode dropdown (5 modes, see "The five modes" above) |
| `button.py` | Reset learning profile button |
| `const.py` | All constants and threshold values |

### Stored files
The integration writes two files to your HA config directory:

- `sim_battery_{id}.json` — SoC, SoH, savings, energy counters (every 10 minutes)
- `sim_battery_{id}_profile.json` — consumption profile (every 30 minutes)

### Version history
| Version | Highlights |
|---|---|
| 6.0.0 | DP optimizer becomes the single source of dispatch truth — the separate live block-search/price-classification logic is removed, live dispatch now executes the DP plan's per-step mode directly. Phase-saldering-aware self-consumption (discharge distributed only over importing phases, proportional to import share, capped per phase). Discharge ramping (not just charge). SoC-dependent charge taper above 85%. `contract_type` and the advisor/score engine code removed entirely. Missed-update gaps (e.g. HA restarts) are now logged and counted instead of silently clipped. Two modes become five: `Eigenverbruik` and `Alleen Ontladen / Verkopen` (manual overrides with no DP involvement) and `Vasthouden` (freezes everything, including solar surplus) join `Automatisch` and `Noodlading (Volladen)`. `sell_reserve_soc` (already configurable, previously unused) is now an active reserve floor for selling, in both the new discharge-only mode and the DP's own sell block. |
| 5.0.0 | Simplified to two modes (Automatisch/Noodlading), economic wear-cost optimizer (replacing the manual cycle budget), real hourly forecast.solar PV data with self-correcting forecast learning, entity set trimmed to a generic-commercial-system level (most diagnostic sensors removed entirely; a handful stay hidden to back the included dashboard cards) |
| 4.0.0 | Smart Pro optimizer, learning process, hardware profiles, attribute layer |
| 3.0.0 | Bug fixes, async I/O, per-phase sim_p sensors, cleanup on unload |
| 2.0.0 | 3-phase support, financial sensors, thermal model |

---

## License & credits

Developed by **Jordy Kleian**.

Hardware profiles based on official datasheets from [Victron Energy](https://www.victronenergy.com) and [Pylontech](https://en.pylontech.com.cn). BatteryLabs 3-Phase is not affiliated with or endorsed by Victron Energy or Pylontech.

---

*BatteryLabs 3-Phase — because smart energy starts with smart insight.*
