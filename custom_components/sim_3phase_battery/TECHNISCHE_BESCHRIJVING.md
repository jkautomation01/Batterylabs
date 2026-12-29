# BatteryLabs 3-Phase — technische beschrijving

Deze beschrijving gaat over hoe de code vandaag daadwerkelijk werkt (manifest-
versie 5.0.0, met een aantal regel-fixes erbovenop uit deze sessie). De
`README.md` in deze map is een marketingtekst voor nieuwe gebruikers en loopt
op een paar punten achter op de code (zie "Verschillen met de README"
onderaan); dit document is de technische tegenhanger.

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
| `number.py` | Bestaat nog, maar ongebruikt sinds 5.0.0 (peak-shaving-instellingen zijn nu vaste interne defaults) |
| `const.py` | Alle constanten/drempelwaarden |
| `hardware_profiles.py` | Datasheet-profielen Victron/Pylontech (vermogen, efficiëntie, temperatuur-derating, degradatie) |
| `dp_optimizer.py` | Dynamic-programming planner — **alleen adviserend**, stuurt de live dispatch niet aan |
| `forecast_learning.py` | EMA-zelfcorrectie van PV-/verbruiksvoorspelling t.o.v. wat er echt gebeurde |
| `advisor.py` | Hardware-sizing-advies (score-engine, draait door maar heeft geen zichtbare entiteiten meer) |

## 3. Twee update-cycli

- **Snel, event-driven** (`handle_p1_update`): vuurt op elke state-change van
  de 6 P1-sensoren (import/export × 3 fasen) — dus zo snel als je P1-
  integratie zelf publiceert (typisch ~1×/s bij DSMR). Hier gebeurt de
  eigenlijke dispatch-beslissing (hieronder, §4) en de fysieke simulatie
  (SoC/temperatuur/efficiëntie-update). `dt` (tijd sinds vorige cyclus) wordt
  geclipt op 5s, voor het geval een sensor een tijdje stil is geweest.
- **Traag, interval** (`update_slow`, elke 60s): ververst de PV-forecast,
  update het geleerde verbruiksprofiel (EMA) en de forecast-learning-
  correctie, herbouwt het DP-plan zodra het huidige planblok verlopen is,
  berekent ROI/restcapaciteit/self-consumption/autarky, laat de score-engine
  en de advisor-module draaien (geen eigen entiteiten meer, zie §8), en
  persisteert het profiel elke `PROFILE_SAVE_INTERVAL_S`.
- `update_logic` (regel 2068 in `sensor.py`) roept beide functies na elkaar
  aan, maar wordt nergens aangeroepen — dode code, waarschijnlijk een restant
  van een oudere single-loop opzet.

## 4. Live dispatch — de daadwerkelijke regels

Dit is waar de batterij *echt* op basis van wordt aangestuurd. Twee modi,
ingesteld via de "BatteryLabs Strategie"-select:

### Noodlading (Volladen) — `MODE_FORCE`
Laadt onvoorwaardelijk op elke fase tot 99,9%, zo snel als omvormer/batterij
toestaan. Geen prijs- of SoC-logica.

### Automatisch — `MODE_AUTO`
Per update-cyclus wordt per fase een vaste regel-hiërarchie doorlopen
(Victron-ESS-stijl: elke regel geldt elke cyclus opnieuw, onafhankelijk van
wat de DP-planner voor dit uur adviseert — die koppeling is bewust
losgemaakt, zie de comments rond regel 1472 in `sensor.py`):

1. **Zon-overschot laden** — alleen als het hele huis per saldo exporteert
   (niet een enkele fase bij faseonbalans): laad met wat die fase exporteert,
   begrensd door omvormer- en laadvermogen.
2. **Netladen tijdens goedkoop blok** — bij negatieve prijs vol vermogen, bij
   een gewoon goedkoop uur 60%, begrensd door de resterende hoofdzekering-
   marge op die fase (`fuse_ampere × 230V × fuse_safety_pct`).
2b. **Verkopen tijdens het duurste blok** — ontladen op vol vermogen
   (niet beperkt tot het huisverbruik van die fase: het overschot gaat
   bewust het net op). Alleen actief als:
   - er een terugleverprijs > 0 is ingesteld (`feed_in_mode`/
     `feed_in_tariff_sensor`/`feed_in_tariff_eur` — zie §6),
   - de huidige tijdstap in het duurste blok valt, en
   - de SoC boven `sell_reserve_soc` zit (met 1,5%-hysteresis naar beneden
     zodra verkopen al bezig was, om flapperen te voorkomen).
   `sell_reserve_soc` wordt altijd afgedwongen op minimaal `min_soc + 10%`,
   ongeacht wat er in de configuratie staat.
3. **Eigenverbruik dekken** — onvoorwaardelijk ontladen zolang de fase
   importeert en de SoC boven `discharge_floor` zit, zonder kunstmatig
   wattplafond (alleen de echte omvormer-/batterijlimiet). `discharge_floor`
   is normaal `min_soc + 2%`, maar wordt opgehoogd zodra het eerstvolgende
   goedkope laadblok nog ver weg is: de verwachte huislast tot dat moment
   (uit het geleerde 7×24-profiel) wordt omgerekend naar een extra SoC-reserve
   (capped op 60 punten), zodat de batterij niet leegloopt uren voordat er
   weer goedkoop bijgeladen kan worden.
4. **Standby** — geen van bovenstaande van toepassing: het net dekt het
   huisverbruik, de batterij staat stil.

Daarnaast, onafhankelijk van welke regel raakt:
- **Laadplafond-hysteresis**: zodra de batterij ooit 99,9% raakte, moet hij
  via regel 3 eerst weer tot 98,9% zakken voordat regel 1/2 opnieuw mag
  laden — anders vechten laden en ontladen elke cyclus om en om zodra de
  batterij net vol genoeg is om het plafond te raken.
- **Batterijverwarming**: onder 5°C schakelt een virtueel verwarmingselement
  van 100W aan (met 2°C hysteresis), geteld als extra huisverbruik op L1 —
  niet als ontlading van de batterij zelf.

Er bestaat in `handle_p1_update` ook nog een derde, niet via de UI
bereikbare `else`-tak met peak-shaving-logica (`ps_threshold_w`/
`ps_min_soc`) — restant van vóór de "twee-modi"-vereenvoudiging in 5.0.0.
`ALL_MODES` bevat alleen `MODE_AUTO` en `MODE_FORCE`, dus deze tak is dode
code zolang niemand `self.data["mode"]` buiten die twee waarden om zet.

## 5. Welk blok is "goedkoop" / "duur"?

Twee smaken, afhankelijk van `contract_type` (zie §9 voor een kanttekening
over dit veld):

- **`Vast tarief`**: een 24-uurs classificatie (`_classify_prices`) wijst elk
  van de komende 24 uur een label toe (`negative`/`cheap`/`normal`/
  `expensive`) relatief t.o.v. elkaar. Goedkoop blok = alle uren met
  `negative`/`cheap`, duur blok = alle uren met `expensive`.
- **`Dynamisch (Zonneplan)`**: een schuivend-venster-zoektocht
  (`_find_cheapest_block_hours` / `_find_most_expensive_block_hours`) vindt
  het aaneengesloten blok met de laagste/hoogste som-prijs, ter grootte van
  precies zoveel uur als er nodig is om de batterij vol te laden
  (`_estimate_charge_hours_needed`) resp. zoveel als er boven de
  verkoopreserve te verkopen valt (`_estimate_sell_hours_available`) —
  gecapt op `CHEAP_BLOCK_MAX_HOURS` (6) resp. `SELL_BLOCK_MAX_HOURS` (4).
  Beide lengtes worden met een Schmitt-trigger-hysteresis (0,5 uur marge
  rond de vorige uitkomst) afgerond, zodat kleine SoC-schommelingen tijdens
  actief laden/ontladen niet elke cyclus een ander blok selecteren.
  De zoektocht blijft binnen *vandaag* zolang vandaag genoeg resterende
  kwartieren heeft om het benodigde blok te vullen — pas als dat niet meer
  past, wordt morgen (zodra de day-ahead-prijzen rond het middaguur binnen-
  komen) meegenomen. Dit voorkomt dat een nét iets beter blok op morgen een
  al aangekondigd blok van vandaag wegkaapt voordat het heeft kunnen draaien.

De gevonden blokken worden getoond in de tekst-sensor
"Laad- en Verkoopvensters" (`laad_verkoop_vensters`, bv. `Vandaag: ⚡ 13:00-
13:45, 💶 16:45-17:30`).

## 6. Prijzen & terugleveringstarief

- `zonneplan_sensor` (optioneel): als die een `forecast`-attribuut met uur-
  of kwartierprijzen heeft, wordt daarop gepland; anders (of zodra de sensor
  geen bruikbare waarde geeft) valt het systeem automatisch terug op
  `fixed_price_eur`. Er is dus geen aparte "contract-type"-keuze meer in de
  wizard — dat wordt afgeleid.
- Terugleverprijs kent drie modi (`feed_in_mode`): `fixed` (vaste
  `feed_in_tariff_eur`, default €0,00 — dus verkopen staat standaard uit),
  `sensor` (leest `feed_in_tariff_sensor` live uit, bv.
  `sensor.zonneplan_current_return_price`), of `zonnebonus`
  (marktprijs + `market_price_markup_eur` − BTW, voor Zonnebonus-achtige
  contracten). `_get_sell_gate_price()` bepaalt of verkopen linksom
  (feed-in > 0) toegestaan is; de DP-planner (§7) gebruikt altijd de platte
  `feed_in_tariff_eur` voor zijn hele vooruitblik-horizon, niet een
  momentopname van de sensor — een los moment is geen eerlijke schatting
  voor uren verderop.

## 7. De DP-planner — alleen advies

`_build_plan_dp` (aangeroepen vanuit `update_slow`) bouwt elke keer dat het
huidige planblok verlopen is een volledig nieuw 24-96-staps plan met
`dp_optimizer.solve()`: een exacte dynamic-programming-oplossing over
(stap × SoC-niveau) die de werkelijke netkosten minimaliseert, met een
economische slijtagekost per ontlaadactie (`wear_coeff_eur × dod²`,
afgeleid van de batterij-vervangingswaarde) in plaats van een hard
cyclusbudget. Input: het prijsforecast, de verwachte huislast per stap (uit
het geleerde profiel + forecast-learning-correctie + PV-aftrek), en het
PV-overschot per stap.

Dit plan voedt alleen de informatieve sensoren ("Plan Actie Huidig Uur",
"Plan SoC Doel", "Volgende Actie", "Verwachte Besparing 24h") en de
dashboard-kaarten — **niet** de live dispatch-regels uit §4. Die twee lagen
zijn bewust losgekoppeld: de planner mag voor het huidige uur iets anders
adviseren dan wat de regels daadwerkelijk doen.

Zonder `use_dp_optimizer` (optie, default aan) valt dit terug op de oudere,
eenvoudigere greedy-planner `_build_plan`.

## 8. Lerend verbruiksprofiel & forecast-learning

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
- **Score-engine & advisor**: `ScoreEngine.update()` en
  `advisor_module.run_advisor()` draaien nog steeds elke trage cyclus en
  vullen `self.data["score_*"]`/`self.data["advies_*"]` — maar sinds 5.0.0
  heeft geen van beide nog een zichtbare entiteit. Puur interne boekhouding.

## 9. Configuratie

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

Kanttekening: `sensor.py` leest ook een `contract_type`-sleutel
(`Dynamisch (Zonneplan)` / `Vast tarief`) om tussen de twee blok-
classificaties uit §5 te kiezen, maar geen van beide flows hierboven zet die
sleutel nog — hij bestaat alleen als hij ooit handmatig in `.storage/
core.config_entries` is gezet (zoals bij de huidige live entry) of door een
oudere versie van de wizard is weggeschreven. Standaard (ontbrekend) valt
hij terug op `Dynamisch (Zonneplan)`.

## 10. Hardware-simulatie

Ongewijzigd t.o.v. de README: Victron MultiPlus-II-profielen (2400W-12000W
per fase afhankelijk van model, temperatuur-derating, kwadratische
efficiëntiecurve) en Pylontech US-serie-profielen (2,4-4,8 kWh per module,
tot 16 in parallel, vlakke LFP-spanningscurve, temperatuur-correctie op
capaciteit, slijtage per cyclus) in `hardware_profiles.py`. Dit is de basis
voor alle vermogens-/capaciteitslimieten die in §4 genoemd worden
(`max_charge_power_w`, `max_discharge_power_w`, `power_at_temp`,
`capacity_factor_at_temp`).

## 11. Sensors & entiteiten

Eén device "BatteryLabs Systeem". Sinds 5.1.0 zijn ook de per-fase- en
DC-bus-sensoren (Netto P1 L1-L3, DC Spanning/Stroom, Inverter L1-L3
Temperatuur/Status) weer standaard zichtbaar, voor de energy-topology-kaart
— dat is nieuwer dan wat de README als "verwijderd in 5.0.0" beschrijft.
Verder, zoals in de README: SoC, totaalvermogen, SoH, tijd-tot-leeg/vol,
besparing (totaal/vandaag/maand), ROI, systeemstatus, modus-select zichtbaar
by default; actie-uitleg, planinfo, restcapaciteit, huisreserve, reset-knop
en de losse kosten-/energie-tellers verborgen (`enabled=False`) maar wel
actief (voor de dashboard-kaarten). "Laad- en Verkoopvensters" is zichtbaar;
"Verkoop Actief" (`verkoop_actief`) is de nieuwste toevoeging (verborgen) —
nog niet in de README's entiteitenlijst opgenomen.

## 12. Verschillen met README.md

Dingen die de marketing-README nog niet (of anders) beschrijft:

- Geen aparte `contract_type`-keuze in de wizard meer, maar de code leest
  dat veld nog wél (§9).
- De duurste-blok-verkoopfunctionaliteit (regel 2b in §4, `sell_reserve_soc`,
  `feed_in_mode`) staat niet in de README's feature-lijst.
- De dynamische `discharge_floor`-ophoging (huisreserve tot het volgende
  goedkope blok, §4) is nieuwer dan de README's "simpelweg `min_soc`"-tekst.
- "Trage cyclus" is een vast 60s-interval, niet "elke 30 minuten" zoals de
  README bij de opslagbestanden suggereert (het profiel wordt wel maar om
  de `PROFILE_SAVE_INTERVAL_S` weggeschreven — het ís elke 30 min, maar de
  *berekening* zelf loopt elke 60s).
- Per-fase/DC-bus-sensoren zijn weer terug (5.1.0) — README zegt nog
  "verwijderd in 5.0.0" (§11).
- `number.py` en de `else`-tak in `handle_p1_update` (§4) zijn dode code.
