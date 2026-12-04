from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import combinations
from math import hypot

from django.db.models import Min

from . import routing
from .geometry import CORRIDOR_MILES, METRES_PER_MILE, RouteGeometry, straight_line_metres
from .models import Station
from .optimizer import MPG, RANGE, Candidate, NoFuelPlan, optimize


@dataclass(frozen=True)
class RoutePlan:
    route: routing.Route
    distance: Decimal
    geometry: RouteGeometry | None
    stations: list[Candidate]
    purchases: list
    cost: Decimal | None
    remaining: Decimal | None
    error: str | None = None

    def summary(self):
        return {
            "preference": self.route.preference,
            "distance_miles": float(self.distance),
            "duration_minutes": round(self.route.duration_seconds / 60, 1),
            "fuel_feasible": self.cost is not None,
            "total_spent_usd": str(self.cost) if self.cost is not None else None,
            "stop_count": len(self.purchases) if self.cost is not None else None,
            "candidate_station_count": len(self.stations),
            "error": self.error,
        }


def price_route(route, starting_fuel):
    distance = (Decimal(str(route.distance_metres)) / Decimal(str(METRES_PER_MILE))).quantize(Decimal("0.001"))
    if distance <= starting_fuel * MPG:
        return RoutePlan(route, distance, None, [], [], Decimal("0.00"), starting_fuel - distance / MPG)
    geometry = RouteGeometry(route.coordinates, distance)
    stations = geometry.candidates(CORRIDOR_MILES)
    try:
        purchases, cost, remaining = optimize(distance, stations, starting_fuel)
    except NoFuelPlan as error:
        return RoutePlan(route, distance, geometry, stations, [], None, None, str(error))
    return RoutePlan(route, distance, geometry, stations, purchases, cost, remaining)


PAIR_SHORTLIST_PER_ORDER = 12
FORWARD_APPROACH_MILES = 8


def estimate_detour(plan, stops, starting_fuel, best_cost):
    extra = Decimal(0)
    inserted = []
    offsets = tuple(Decimal(str(round(site.offset_miles, 3))) for site in stops)
    for station, offset in zip(stops, offsets):
        inserted.append(replace(station, mile=station.mile + extra + offset))
        extra += 2 * offset

    distance = plan.distance + extra
    min_price = min(site.price for site in (*plan.stations, *stops))
    cost_floor = max(Decimal(0), distance / MPG - starting_fuel) * min_price
    if best_cost is not None and cost_floor >= best_cost:
        return None

    shifted = [
        replace(site, mile=site.mile + sum(
            (2 * offset for stop, offset in zip(stops, offsets) if stop.mile < site.mile),
            Decimal(0),
        ))
        for site in plan.stations
    ]
    try:
        purchases, cost, _ = optimize(distance, [*shifted, *inserted], starting_fuel)
    except NoFuelPlan:
        return None
    purchased_ids = {site.station.opis_id for site, _, _ in purchases}
    if all(stop.station.opis_id in purchased_ids for stop in stops):
        return cost
    return None


def extend_detour(plan, pair, nearby, starting_fuel):
    """Check forward travel through a third stop before requesting a road route."""
    def forward_cost(stops):
        # Approximate leaving the route before a station and rejoining ahead.
        modeled = tuple(replace(site, offset_miles=hypot(site.offset_miles, FORWARD_APPROACH_MILES)
                                - FORWARD_APPROACH_MILES) for site in stops)
        return estimate_detour(plan, modeled, starting_fuel, None)

    best = pair
    best_cost = forward_cost(pair)
    if best_cost is None:
        return best
    pair_ids = {site.station.opis_id for site in pair}
    for site in nearby:
        if site.station.opis_id in pair_ids:
            continue
        stops = tuple(sorted((*pair, site), key=lambda stop: stop.mile))
        cost = forward_cost(stops)
        if cost is not None and cost < best_cost:
            best, best_cost = stops, cost
    return best


def promising_fuel_waypoints(plans, starting_fuel):
    """Rank modeled visits before spending one request on real road geometry."""
    floor = Station.objects.filter(latitude__isnull=False, longitude__isnull=False).aggregate(price=Min("price"))["price"]
    if floor is None:
        return ()
    best_cost = min((plan.cost for plan in plans if plan.cost is not None), default=None)
    best = ()
    best_pair_context = None
    for plan in plans:
        radius = RANGE
        if best_cost is not None:
            affordable_miles = (starting_fuel + best_cost / floor) * MPG
            radius = min(radius, (affordable_miles - plan.distance) / 2)
        if radius <= CORRIDOR_MILES:
            continue
        nearby = [site for site in plan.geometry.candidates(radius) if site.offset_miles > CORRIDOR_MILES]
        for station in nearby:
            cost = estimate_detour(plan, (station,), starting_fuel, best_cost)
            if cost is not None and (best_cost is None or cost < best_cost):
                best_cost, best = cost, (station,)
                best_pair_context = None

        # Keep both cheap stations and stations with little extra driving, even
        # when neither member can make a valid single-stop detour on its own.
        cheap = sorted(nearby, key=lambda site: (site.price, site.offset_miles))[:PAIR_SHORTLIST_PER_ORDER]
        close = sorted(nearby, key=lambda site: (site.offset_miles, site.price))[:PAIR_SHORTLIST_PER_ORDER]
        shortlist = {site.station.opis_id: site for site in (*cheap, *close)}
        ordered = sorted(shortlist.values(), key=lambda site: site.mile)
        for first, second in combinations(ordered, 2):
            cost = estimate_detour(plan, (first, second), starting_fuel, best_cost)
            if cost is not None and (best_cost is None or cost < best_cost):
                best_cost, best = cost, (first, second)
                best_pair_context = (plan, nearby)
    if best_pair_context is not None:
        plan, nearby = best_pair_context
        best = extend_detour(plan, best, nearby, starting_fuel)
    return tuple((site.station.longitude, site.station.latitude) for site in best)


def shortest_route(start, finish, calls):
    try:
        return routing.directions(start, finish, calls, preference="shortest")
    except routing.RouteProviderError:
        return None


def base_routes(start, finish, starting_fuel, calls, on_initial_route=None):
    remaining_calls = routing.MAX_PROVIDER_CALLS - calls.snapshot()["total"]
    # Allow for both road snaps and mileage rounding when ruling out a one-tank trip.
    minimum_distance = straight_line_metres(start, finish) - 2 * routing.ENDPOINT_SNAP_METRES
    can_compare_in_parallel = (
        remaining_calls >= 2 and minimum_distance > float(starting_fuel * MPG) * METRES_PER_MILE + 1
    )
    if can_compare_in_parallel:
        with ThreadPoolExecutor(max_workers=1) as worker:
            shortest = worker.submit(shortest_route, start, finish, calls)
            fastest = price_route(routing.directions(start, finish, calls), starting_fuel)
            if on_initial_route and fastest.cost != 0:
                on_initial_route(fastest)
            return fastest, shortest.result(), True

    fastest = price_route(routing.directions(start, finish, calls), starting_fuel)
    if fastest.cost == 0 or calls.snapshot()["total"] >= routing.MAX_PROVIDER_CALLS:
        return fastest, None, False
    if on_initial_route:
        on_initial_route(fastest)
    return fastest, shortest_route(start, finish, calls), True


def compare_routes(start, finish, starting_fuel, calls, *, on_initial_route=None):
    fastest, shortest, compared = base_routes(start, finish, starting_fuel, calls, on_initial_route)
    options = [fastest]
    status = "provider_budget"
    if fastest.cost == 0:
        status = "zero_cost_on_fastest"
    elif compared:
        if shortest is None:
            status = "alternative_unavailable"
        elif shortest.coordinates == fastest.route.coordinates and shortest.distance_metres == fastest.route.distance_metres:
            status = "same_path"
        else:
            options.append(price_route(shortest, starting_fuel))
            status = "compared"
        if calls.snapshot()["total"] < routing.MAX_PROVIDER_CALLS and all(plan.cost != 0 for plan in options):
            waypoints = promising_fuel_waypoints(options, starting_fuel)
            if waypoints:
                try:
                    route = routing.directions(start, finish, calls, preference="shortest", fuel_waypoints=waypoints)
                except routing.RouteProviderError:
                    pass  # The optional detour cannot invalidate a confirmed baseline.
                else:
                    if all(route.coordinates != plan.route.coordinates for plan in options):
                        options.append(price_route(route, starting_fuel))
                        status = "compared"

    selected = min((plan for plan in options if plan.cost is not None),
                   key=lambda plan: (plan.cost, plan.route.duration_seconds), default=None)
    return selected, [plan.summary() for plan in options], status
