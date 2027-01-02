"""
BatteryLabs 3-Phase -- DP Optimizer

Vervangt de greedy prioriteitsketen-heuristiek in _build_plan() door een
exact-optimale dynamic-programming-oplossing over de volledige forecast-
horizon (typisch 24-96 stappen, afhankelijk van de brondata-resolutie).

Waarom DP i.p.v. LP/scipy: scipy is niet beschikbaar op een standaard HAOS-
installatie. DP is hier bovendien geschikter dan lineair programmeren omdat
de SoC-grenzen natuurlijke discrete constraints zijn en de actieruimte
(laad/ontlaad-vermogen) toch al gediscretiseerd wordt.

Toestandsruimte: (stap, SoC-niveau). Voor elke toestand wordt achterwaarts
(van het einde van de horizon terug naar nu) de minimale totale netkosten
berekend, en de bijbehorende optimale actie opgeslagen. Dit garandeert een
global optimum binnen de gekozen resolutie.

Slijtagekosten i.p.v. een hard cyclusbudget: elke ontlaadactie krijgt een
economische slijtagekost (wear_coeff_eur * dod_fractie^2) die de aanroeper
afleidt uit de daadwerkelijke batterij-vervangingswaarde en cycluslevensduur
(zie BatteryCoordinator._build_plan_dp). Zo cyclet de optimizer vanzelf
minder bij kleine prijsspreads en meer bij grote -- zonder een handmatig
geplafonneerd cyclusbudget. Dit elimineert ook de budget-dimensie uit de
toestandsruimte, wat de DP flink versnelt (minder dimensies om te doorzoeken).

Tijdresolutie: prices_eur mag zowel uur- als kwartierdata bevatten. De
step_hours-parameter geeft aan hoeveel klokuren 1 stap beslaat (1.0 =
uurprijzen, 0.25 = kwartierprijzen). house_load_kwh en pv_surplus_kwh moeten
door de aanroeper al geschaald zijn naar energie per stap.

Eén waarheidsbron voor dispatch: elke DPResult draagt naast de rauwe
action_kwh/target_soc ook een target_mode (IDLE/CHARGE_GRID/DISCHARGE_SELL/
SELF_CONSUME) en een soc_floor/soc_ceiling-band. De live regelaar
(BatteryCoordinator.handle_p1_update) voert dit per stap uit in plaats van
zelf een los goedkoop/duur-blok te zoeken -- target_mode is dus de enige
plek waar die classificatie gebeurt.

Kosten per stap: wat per saldo van het net komt kost de inkoopprijs, wat het
net op gaat levert de terugleverprijs van die stap op. Stroom die aan het eind
van de horizon over is, telt voor de laagste inkoopprijs uit de horizon --
anders zou de planner die voor elk bedrag boven nul verkopen.
"""
from __future__ import annotations

import time
import logging
from dataclasses import dataclass

_LOGGER = logging.getLogger(__name__)

INF = float("inf")

# Dode-band in kWh per stap: action_kwh binnen deze marge rond 0 telt als
# IDLE i.p.v. een piepklein laad/ontlaad-"actie" dat alleen afrondingsruis is.
ACTION_DEADBAND_KWH = 0.02

MODE_IDLE = "IDLE"
MODE_CHARGE_GRID = "CHARGE_GRID"
MODE_DISCHARGE_SELL = "DISCHARGE_SELL"
MODE_SELF_CONSUME = "SELF_CONSUME"


@dataclass
class DPResult:
    """Een regel van de geoptimaliseerde planning voor een specifieke stap."""
    hour_offset: int
    price_eur: float
    action_kwh: float
    target_soc: float
    sustainability_score: float
    target_mode: str = MODE_IDLE
    soc_floor: float = 0.0
    soc_ceiling: float = 0.0


def _states(lo: float, hi: float, step: float) -> list:
    n = max(1, int(round((hi - lo) / step)) + 1)
    return [lo + i * step for i in range(n)]


def _value_at(row: list, soc: float, lo: float, step: float) -> float:
    """Toekomstige kosten bij een SoC tussen twee niveaus in. Afronden op het
    dichtstbijzijnde niveau zou een kleine ontlading (minder dan een half
    niveau per kwartier) gratis maken. Buiten de grenzen loopt de lijn door,
    zodat stroom boven max_soc niet als waardeloos wordt weggedaan."""
    if len(row) == 1:
        return row[0]
    pos = (soc - lo) / step
    i = max(0, min(int(pos), len(row) - 2))
    return row[i] + (row[i + 1] - row[i]) * (pos - i)


def solve(
    prices_eur, house_load_kwh, sustainability, start_soc, cap_kwh, eta,
    max_power_kw, min_soc, max_soc, wear_coeff_eur=0.0, pv_surplus_kwh=None,
    feed_in_eur=None, sustainability_weight=0.0, soc_step=1.0, action_step_kw=1.0,
    step_hours=1.0,
):
    """
    Lost de optimale laad/ontlaad-planning op over len(prices_eur) stappen.

    wear_coeff_eur: slijtagekost in euro voor één volledige cyclus (dod=1.0)
    van het hele batterijpakket. De kost voor een actie schaalt kwadratisch
    met de ontladingsdiepte van die stap (wear_coeff_eur * dod^2), passend
    bij het degradatiemodel in hardware_profiles.PylontechProfile.

    sustainability_weight: 0.0 = puur financieel optimaliseren, > 0 geeft een
    kleine kostenkorting bij hogere sustainability_score, als tie-breaker
    tussen anders vergelijkbare stappen (nooit dominant over de prijs zelf).

    step_hours: duur van 1 stap in prices_eur, in klokuren (1.0 = uurprijzen,
    0.25 = kwartierprijzen).

    feed_in_eur: terugleverprijs per stap, even lang als prices_eur (None =
    teruglevering levert niets op).

    Retourneert (planning, verwachte_totale_kosten_eur).
    """
    t_start = time.monotonic()
    n_hours = len(prices_eur)
    if n_hours == 0:
        return [], 0.0

    soc_states = _states(min_soc, max_soc, soc_step)
    n_soc = len(soc_states)

    actions_kw = [
        i * action_step_kw
        for i in range(int(-max_power_kw / action_step_kw), int(max_power_kw / action_step_kw) + 1)
    ]

    feed_in = feed_in_eur or [0.0] * n_hours
    surplus = pv_surplus_kwh or [0.0] * n_hours
    max_sust = max(sustainability) if sustainability and max(sustainability) > 0 else 1.0

    def net_cost(h, action_kwh, price):
        """(kosten, kWh per saldo van het net) van deze actie in stap h."""
        grid_kwh = house_load_kwh[h] - surplus[h] + (action_kwh / eta if action_kwh > 0 else action_kwh * eta)
        return grid_kwh * (price if grid_kwh > 0 else feed_in[h]), grid_kwh

    def step_soc(soc, action_kwh):
        return soc + (action_kwh * eta if action_kwh > 0 else action_kwh / eta) / cap_kwh * 100

    def best(h, soc):
        """Goedkoopste actie in stap h vanaf deze SoC: (kosten, actie)."""
        sust = (sustainability[h] / max_sust) if h < len(sustainability) else 0.0
        price = prices_eur[h] * (1.0 - sustainability_weight * sust)
        # Naast de vaste vermogensstappen ook precies het eigen huis dekken.
        cover = min(max(0.0, house_load_kwh[h] - surplus[h]) / eta, max_power_kw * step_hours)
        found = (INF, 0.0)
        for action_kwh in [kw * step_hours for kw in actions_kw] + [-cover]:
            new_soc = step_soc(soc, action_kwh)
            if (action_kwh < 0 and new_soc < min_soc - 1e-6) or (action_kwh > 0 and new_soc > max_soc + 1e-6):
                continue
            total = net_cost(h, action_kwh, price)[0] + _value_at(value[h + 1], new_soc, min_soc, soc_step)
            if action_kwh < 0:
                total += wear_coeff_eur * (abs(action_kwh) / cap_kwh) ** 2
            if total < found[0]:
                found = (total, action_kwh)
        return found

    left_eur = max(0.0, min(prices_eur))
    value = [[0.0] * n_soc for _ in range(n_hours)]
    value.append([-(soc - min_soc) / 100 * cap_kwh * left_eur for soc in soc_states])
    policy = [[0.0] * n_soc for _ in range(n_hours)]
    for h in range(n_hours - 1, -1, -1):
        for si, soc in enumerate(soc_states):
            value[h][si], policy[h][si] = best(h, soc)

    soc = start_soc
    total_cost = 0.0
    results = []

    for h in range(n_hours):
        _, action_kwh = best(h, soc)
        soc_before = soc
        price = prices_eur[h]
        sust = sustainability[h] if h < len(sustainability) else 0.0
        new_soc = step_soc(soc, action_kwh)
        cost, grid_kwh = net_cost(h, action_kwh, price)
        total_cost += cost
        soc = new_soc

        if action_kwh > ACTION_DEADBAND_KWH:
            target_mode = MODE_CHARGE_GRID
        elif action_kwh < 0:
            target_mode = MODE_DISCHARGE_SELL if grid_kwh < -ACTION_DEADBAND_KWH else MODE_SELF_CONSUME
        else:
            target_mode = MODE_IDLE

        soc_margin = soc_step / 2.0
        soc_floor = max(min_soc, min(soc_before, new_soc) - soc_margin)
        if target_mode == MODE_SELF_CONSUME:
            # Vraagt het huis meer dan voorspeld, dan mag de batterij door tot de
            # SoC waarop het plan de stroom liever voor een duurder uur bewaart.
            for si in range(n_soc - 1, -1, -1):
                if soc_states[si] > soc_floor:
                    continue
                if policy[h][si] >= 0:
                    break
                soc_floor = soc_states[si]
        soc_ceiling = min(max_soc, max(soc_before, new_soc) + soc_margin)

        results.append(DPResult(
            hour_offset=h, price_eur=price, action_kwh=action_kwh,
            target_soc=round(soc, 1), sustainability_score=sust,
            target_mode=target_mode,
            soc_floor=round(soc_floor, 2), soc_ceiling=round(soc_ceiling, 2),
        ))

    elapsed = time.monotonic() - t_start
    _LOGGER.info(
        "BatteryLabs DP-optimizer: %d stappen (%.2fu elk), %d SoC-niveaus, "
        "%.2fs, verwachte kosten EUR %.4f", n_hours, step_hours, n_soc, elapsed, total_cost,
    )
    return results, total_cost
