from dataclasses import dataclass
from decimal import Decimal

MPG = Decimal(10)
RANGE = Decimal(500)
CENT = Decimal("0.01")


class NoFuelPlan(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    mile: Decimal
    price: Decimal
    station: object
    offset_miles: float = 0.0


def optimize(distance, candidates, starting_fuel):
    """Minimum purchase cost over fixed, ordered route positions.

    At each station buy enough to reach the next strictly cheaper stop within
    range, or fill up (limited by distance to destination). Initial fuel is
    inventory and has no cost in this plan. No terminal reserve is required.
    """
    if not 0 <= starting_fuel <= RANGE / MPG:
        raise ValueError("Starting fuel must be between 0 and 50 gallons.")
    ordered = sorted(candidates, key=lambda item: (item.mile, item.price))
    stops = []
    for site in ordered:
        if not 0 <= site.mile < distance:
            continue
        if not stops or stops[-1].mile != site.mile:
            stops.append(site)
    stops.append(Candidate(distance, Decimal(0), None))

    # Monotonic stack locates the nearest cheaper purchase opportunity in O(n).
    next_cheaper = [None] * len(stops)
    stack = []
    for index in range(len(stops) - 1, -1, -1):
        while stack and stops[stack[-1]].price >= stops[index].price:
            stack.pop()
        if stack:
            next_cheaper[index] = stops[stack[-1]].mile
        stack.append(index)

    fuel, previous, total = starting_fuel, Decimal(0), Decimal(0)
    purchases = []
    for index, site in enumerate(stops):
        leg_fuel = (site.mile - previous) / MPG
        if fuel < leg_fuel:
            reachable_mile = previous + fuel * MPG
            next_point = "the next mapped fuel station" if site.station is not None else "the destination"
            raise NoFuelPlan(
                f"Available fuel reaches mile {reachable_mile:.3f}. "
                f"{next_point.capitalize()} is at mile {site.mile:.3f}."
            )
        fuel -= leg_fuel
        if site.station is None:
            break
        target = min(distance - site.mile, RANGE)
        cheaper = next_cheaper[index]
        if cheaper is not None:
            target = min(target, cheaper - site.mile)
        gallons = max(Decimal(0), target / MPG - fuel)
        if gallons:
            amount = gallons * site.price
            total += amount
            purchases.append((site, gallons, amount))
            fuel += gallons
        previous = site.mile
    return purchases, total.quantize(CENT), fuel
