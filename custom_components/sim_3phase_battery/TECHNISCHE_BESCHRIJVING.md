# BatteryLabs 3-Phase — technische beschrijving

Deze beschrijving gaat over hoe de code vandaag daadwerkelijk werkt (manifest-
versie 6.0.0). De `README.md` in deze map is een marketingtekst voor nieuwe
gebruikers; dit document is de technische tegenhanger.

## 1. Wat het is

Een Home Assistant custom integration die een virtueel 3-fase thuisbatterij-
systeem (Victron MultiPlus-II omvormers + Pylontech LFP-batterijen) simuleert
op basis van je echte P1-meterstanden. Er wordt geen hardware aangestuurd —
het is een pure software-simulatie die continu bijhoudt wat een echte
batterij zou doen, inclusief besparing, SoH, en een vooruitblik-planner.

## 2. Bestandsoverzicht

| Bestand | Rol |
|---|---|
| `__init__.py` | Setup: maakt de coordinator, abonneert op P1-sensor-events (snelle cyclus) en een 60s-interval (trage cyclus), herlaadt bij optie-wijzigingen |
| `sensor.py` | De coordinator (`BatteryCoordinator`) — alle simulatie-, dispatch- en planlogica — plus alle sensor-entiteiten |
| `config_flow.py` | Setup-wizard (4 stappen) en options-flow (menu met dezelfde secties) |
| `select.py` | De modus-dropdown ("BatteryLabs Strategie") |
| `button.py` | Knop om het leerprofiel te resetten |
| `const.py` | Alle constanten/drempelwaarden |
| `hardware_profiles.py` | Datasheet-profielen Victron/Pylontech (vermogen, efficiëntie, temperatuur-derating, SoC-afhankelijke laadtaper, degradatie) |
| `dp_optimizer.py` | Dynamic-programming planner — **enige bron van dispatch-waarheid**, elke stap krijgt een `target_mode` die de live dispatch rechtstreeks uitvoert |
| `forecast_learning.py` | EMA-zelfcorrectie van PV-/verbruiksvoorspelling t.o.v. wat er echt gebeurde |

`number.py` en `advisor.py` (hardware-sizing-advies/score-engine) zijn in
6.0.0 volledig verwijderd — geen van beide had nog een functie of zichtbare
entiteit.

## 3. Twee update-cycli

- **Snel, event-driven** (`handle_p1_update`): vuurt op elke state-change van
  de 6 P1-sensoren (import/export × 3 fasen) — dus zo snel als je P1-
  integratie zelf publiceert (typisch ~1×/s bij DSMR). Hier gebeurt de
  eigenlijke dispatch-beslissing (hieronder, §4) en de fysieke simulatie
  (SoC/temperatuur/efficiëntie-update). `dt` (tijd sinds vorige cyclus) wordt
  geclipt op 5s voor de dispatch-berekening zelf, maar elke tussenpoos > 30s
  (bv. een HA-herstart) wordt nu wel gelogd en geteld (`_last_update_gap_s`/
  `_update_gaps_count`) — transparant i.p.v. stilzwijgend genegeerd.
- **Traag, interval** (`update_slow`, elke 60s): ververst de PV-forecast,
  update het geleerde verbruiksprofiel (EMA) en de forecast-learning-
  correctie, herbouwt het DP-plan zodra het huidige planblok verlopen is,
  berekent ROI/restcapaciteit/self-consumption/autarky, en persisteert het
  profiel elke `PROFILE_SAVE_INTERVAL_S`.

## 4. Live dispatch — DP-plan is de enige waarheidsbron

Vijf modi, ingesteld via de "BatteryLabs Strategie"-select (`ALL_MODES`).
Onafhankelijk van de gekozen modus blijft altijd actief, bovenaan
`handle_p1_update`: dt-gap-transparantie, batterijverwarming, en de
hoofdzekering-capaciteitsberekening per fase.

### Noodlading (Volladen) — `MODE_FORCE_CHARGE`
Laadt onvoorwaardelijk op elke fase tot 99,9%, zo snel als omvormer/batterij
toestaan. Geen prijs- of SoC-logica.

### Vasthouden — `MODE_HOLD`
Bevriest laden én ontladen volledig — ook zon-overschot wordt genegeerd (de
enige modus die dat doet; elke andere modus laat PV-overschot altijd door).
Alleen de altijd-actieve veiligheidslaag hierboven blijft draaien.

### Eigenverbruik — `MODE_SELF_CONSUME_ONLY`
Handmatige override zonder DP-handel: zon-overschot laden (regel 1 hieronder,
via `_dispatch_solar_charge`) + fase-saldering-aware eigenverbruik-ontlading
(`_dispatch_self_consume`, dezelfde methode als `auto`'s `SELF_CONSUME`-tak)
tot vloer `min_soc + 2%`. Geen netladen, geen bewuste verkoop, DP-plan wordt
niet gelezen.

### Alleen Ontladen / Verkopen — `MODE_DISCHARGE_ONLY`
Handmatige override: zon-overschot laden + geforceerd vol ontlaadvermogen
(zelfde patroon als `auto`'s `DISCHARGE_SELL`-tak: huisverbruik wordt
automatisch gedekt, het overschot gaat het net op) tot vloer
`max(min_soc + 10%, sell_reserve_soc)`. Geen netladen, niet prijs-gated — dit
is een bewuste handmatige beslissing, los van de DP.

### Automatisch — `MODE_AUTO`
Per update-cyclus wordt per fase een vaste regel-hiërarchie doorlopen. In
tegenstelling tot vóór 6.0.0 is er geen eigen blok-zoek/classificatielogica
meer in de live loop — die leest rechtstreeks `current_plan =
self._plan_entry_at(now_utc)` (het door `dp_optimizer.solve()` berekende
plan, zie §5) en voert `current_plan["target_mode"]` uit:

1. **Zon-overschot laden** — ongewijzigd, geldt altijd als eerste, ongeacht
   wat de DP voor dit moment adviseert: alleen als het hele huis per saldo
   exporteert (niet een enkele fase bij faseonbalans), laad met wat die fase
   exporteert, begrensd door omvormer- en laadvermogen.
2. **`CHARGE_GRID`** — laad met het door de DP geplande vermogen voor deze
   stap (`action_kwh` omgerekend naar W per fase), begrensd door omvormer-,
   laad- en hoofdzekeringlimiet (`fuse_ampere × 230V × fuse_safety_pct`), via
   `_ramp_charge` (geen sprongen groter dan `CHARGE_RAMP_W_PER_S × dt`).
3. **`DISCHARGE_SELL`** — ontladen op vol beschikbaar vermogen (niet beperkt
   tot het huisverbruik van die fase: het overschot gaat bewust het net op),
   via ramp (`_ramp_discharge`, zelfde snelheid als laden), begrensd door een
   harde vloer `max(min_soc + 10%, sell_reserve_soc)` (met dezelfde
   1,5%-hysteresis als de `SELF_CONSUME`-vloer hieronder) — een extra net
   tegen SoC-drift t.o.v. het door de DP geplande traject (de DP respecteert
   `min_soc` zelf al bij het plannen; dit vangt afwijking van de realiteit
   t.o.v. dat plan op). Dezelfde vloer geldt voor `discharge_only` (zie
   boven).
4. **`SELF_CONSUME`** — fase-saldering-aware: `_dispatch_self_consume`
   bepaalt eerst het huis-totaal (`p_net_real`); is dat onder de drempel,
   geen ontlading. Is het erboven, dan wordt de benodigde ontlading verdeeld
   over de fasen die zélf importeren, naar rato van elke fase's aandeel in
   de totale import — een fase die al exporteert krijgt nooit ontlading
   toegewezen. Elke fase blijft begrensd door zijn eigen omvormer-
   ontlaadlimiet; overschot wordt herverdeeld naar fasen met nog headroom.
   Wordt ook uitgevoerd als het plan ontbreekt/verlopen is (fallback — zie
   punt 6).
5. **`IDLE`** — standby, reserve beschermd, het net dekt het verbruik.
6. **Fallback** (geen `current_plan` beschikbaar): simpele `SELF_CONSUME` +
   zon-overschot (punt 1), zonder enige blok-zoek-logica.

Daarnaast, onafhankelijk van welke regel raakt:
- **Laadplafond-hysteresis**: zodra de batterij ooit 99,9% raakte, moet de
  SoC eerst weer tot 98,9% zakken voordat regel 1/2 opnieuw mag laden.
- **`discharge_floor`**: de ondergrens voor `SELF_CONSUME`-ontlading komt nu
  uit `current_plan["soc_floor"]` (door de DP berekend voor deze specifieke
  stap, over de hele planhorizon) in plaats van een los "overbrug tot het
  volgende goedkope blok"-algoritme.
- **Batterijverwarming**: onder 5°C schakelt een virtueel verwarmingselement
  van 100W aan (met 2°C hysteresis), geteld als extra huisverbruik op L1 —
  niet als ontlading van de batterij zelf.

## 5. De DP-planner — enige bron van dispatch-waarheid

`_build_plan_dp` (aangeroepen vanuit `update_slow`) bouwt elke keer dat het
huidige planblok verlopen is een volledig nieuw 24-96-staps plan met
`dp_optimizer.solve()`: een exacte dynamic-programming-oplossing over
(stap × SoC-niveau) die de werkelijke netkosten minimaliseert, met een
economische slijtagekost per ontlaadactie (`wear_coeff_eur × dod²`,
afgeleid van de batterij-vervangingswaarde) in plaats van een hard
cyclusbudget. Input: het prijsforecast, de verwachte huislast per stap (uit
het geleerde profiel + forecast-learning-correctie + PV-aftrek), en het
PV-overschot per stap.

Elke `DPResult`-stap draagt behalve `target_soc`/`action_kwh` ook
`target_mode` (`IDLE`/`CHARGE_GRID`/`DISCHARGE_SELL`/`SELF_CONSUME`,
afgeleid uit `action_kwh` t.o.v. de geplande huislast) en `soc_floor`/
`soc_ceiling` (de SoC-band voor die stap). Dit plan voedt zowel de
informatieve sensoren ("Plan Actie Huidig Uur", "Plan SoC Doel", "Volgende
Actie", "Verwachte Besparing 24h", "Laad- en Verkoopvensters") als — sinds
6.0.0 — de live dispatch-regels uit §4 rechtstreeks. Er is geen aparte
greedy-fallback-planner meer: als de DP faalt of timeout geeft, blijft
gewoon het vorige plan staan totdat de volgende cyclus opnieuw probeert.

Terugleverprijs voor de hele horizon komt uit `_get_feed_in_price()` (niet
een hardcoded veld): voor `feed_in_mode: fixed` is dat gewoon
`feed_in_tariff_eur`, voor `sensor`/`zonnebonus` is het een live
momentopname — er bestaat geen terugleverprijs-forecast voor die twee
modi, dus een momentopname is de best beschikbare schatting voor de hele
planhorizon.

"Laad- en Verkoopvensters" (`laad_verkoop_vensters`) wordt rechtstreeks uit
de `target_mode`-segmenten van het plan opgebouwd, met versnippering-
preventie: een geïsoleerde 1-staps onderbreking tussen twee segmenten van
dezelfde strategie wordt samengevoegd, en een geïsoleerd 1-staps venster
tussen twee andere strategieën wordt weggelaten.

## 6. Prijzen & terugleveringstarief

- `zonneplan_sensor` (optioneel): als die een `forecast`-attribuut met uur-
  of kwartierprijzen heeft, wordt daarop gepland; anders (of zodra de sensor
  geen bruikbare waarde geeft) valt het systeem automatisch terug op
  `fixed_price_eur`. Er is geen aparte "contract-type"-keuze — dat wordt
  afgeleid, en `contract_type` wordt nergens meer gelezen of geschreven.
- Terugleverprijs kent drie modi (`feed_in_mode`): `fixed` (vaste
  `feed_in_tariff_eur`, default €0,00 — dus verkopen staat standaard uit),
  `sensor` (leest `feed_in_tariff_sensor` live uit, bv.
  `sensor.zonneplan_current_return_price`), of `zonnebonus`
  (marktprijs + `market_price_markup_eur` − BTW, voor Zonnebonus-achtige
  contracten). Of verkopen (via `DISCHARGE_SELL`/`discharge_only`)
  daadwerkelijk doorgaat wordt bepaald door de SoC-vloer in §4, niet door
  een losse prijspoort — de DP beslist zelf al of verkopen de moeite waard
  is bij het plannen.

## 7. Lerend verbruiksprofiel & forecast-learning

- **Profiel**: een 7×24-raster (dag × uur) met een EMA
  (`PROFILE_EMA_ALPHA`) van het bruto huisverbruik (import + wat de
  batterij op dat moment bijdroeg). Na ~1 week krijgt het profiel steeds
  meer gewicht in de planning (`profile_weight`, lineair van 0 naar 1 tussen
  dag 7 en 14), na 2 weken volledig gewicht. Wordt elke
  `PROFILE_SAVE_INTERVAL_S` naar `sim_battery_{id}_profile.json`
  weggeschreven; te resetten via de knop of de reset-optie (besparing/SoH
  blijven dan behouden).
- **Forecast-learning**: vergelijkt elk uur de voorspelde PV/verbruikswaarde
  met wat er daadwerkelijk gebeurde en past een correctiefactor toe op
  toekomstige voorspellingen (`forecast_learning.py`) — onafhankelijk van
  het profiel zelf.

## 8. Configuratie

Setup-wizard, 4 stappen (herbruikt 1-op-1 in de options-flow als los menu):

1. **Sensoren** — P1 import/export per fase (verplicht), temperatuursensor
   (optioneel, default 20°C).
2. **Hardware** — batterijmodel + aantal modules (1-16), omvormermodel,
   `min_soc` (5-50%, default 10%), `sell_reserve_soc` (15-70%, default 30%,
   wordt bij gebruik altijd gevloerd op `min_soc + 10`), hoofdzekering-
   ampère + veiligheidspercentage, optionele systeemkostprijs (voor ROI).
3. **Energie** — prijssensor (optioneel) + vast tarief, `feed_in_mode` +
   bijbehorende velden, markup/BTW voor de zonnebonus-variant.
4. **Zon** — forecast.solar-sensor (optioneel; leeg = geen PV, systeem
   gebruikt dan een Gaussische schatting in plaats van een echte forecast).

`dp_reserve_floor_soc` (voorheen `peak_shaving_min_soc`) is een interne
vloer-verhoger voor de DP (`min_soc = max(min_soc, dp_reserve_floor_soc)`,
default 15%) — niet via de wizard instelbaar, wel gemigreerd uit oudere
opgeslagen state onder de oude sleutelnaam.

## 9. Hardware-simulatie

Victron MultiPlus-II-profielen (2400W-12000W per fase afhankelijk van
model, temperatuur-derating, kwadratische efficiëntiecurve) en Pylontech
US-serie-profielen (2,4-4,8 kWh per module, tot 16 in parallel, vlakke LFP-
spanningscurve, temperatuur-correctie op capaciteit, slijtage per cyclus) in
`hardware_profiles.py`. Sinds 6.0.0 taper't `max_charge_power_w` bovendien
lineair terug boven 85% SoC (naar 20% van het nominale laadvermogen bij
100%), net als een echte lader zijn stroom afbouwt richting volle lading.
Dit is de basis voor alle vermogens-/capaciteitslimieten die in §4 genoemd
worden (`max_charge_power_w`, `max_discharge_power_w`, `power_at_temp`,
`capacity_factor_at_temp`).

## 10. Sensors & entiteiten

Eén device "BatteryLabs Systeem". Zoals in de README: SoC, totaalvermogen,
SoH, tijd-tot-leeg/vol, besparing (totaal/vandaag/maand), ROI, systeemstatus,
modus-select, per-fase- en DC-bus-sensoren zichtbaar by default; actie-
uitleg, planinfo, restcapaciteit, huisreserve, reset-knop en de losse kosten-
/energie-tellers verborgen (`enabled=False`) maar wel actief (voor de
dashboard-kaarten). "Laad- en Verkoopvensters" en "Verkoop Actief"
(`verkoop_actief`) zijn zichtbaar/verborgen zoals in de README beschreven.

`Actie Nu`/`Actie Reden` lezen sinds 6.0.0 rechtstreeks `target_mode` en de
`reason`-tekst van het actieve DP-plan-vak in plaats van losse live-regels
te herinterpreteren.
