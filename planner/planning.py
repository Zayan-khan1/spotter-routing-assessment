from dataclasses import dataclass, replace
from decimal import Decimal

from . import routing
from .geometry import CORRIDOR_MILES, METRES_PER_MILE, route_candidates
from .optimizer import NoFuelPlan, optimize


@dataclass(frozen=True)
class RoutePlan:
    route: routing.Route
    distance: Decimal
    candidate_count: int
    purchases: list
    cost: Decimal | None
    remaining: Decimal | None
    error: str | None = None

    def summary(self, *, within_time_limit):
        return {
            "preference": self.route.preference,
            "distance_miles": float(self.distance),
            "duration_minutes": round(self.route.duration_seconds / 60, 1),
            "fuel_feasible": self.cost is not None,
            "within_time_limit": within_time_limit,
            "total_spent_usd": str(self.cost) if self.cost is not None else None,
            "stop_count": len(self.purchases) if self.cost is not None else None,
            "candidate_station_count": self.candidate_count,
            "error": self.error,
        }


def price_route(route, starting_fuel):
    distance = (Decimal(str(route.distance_metres)) / Decimal(str(METRES_PER_MILE))).quantize(Decimal("0.001"))
    candidates = route_candidates(route.coordinates, distance)
    try:
        purchases, cost, remaining = optimize(distance, candidates, starting_fuel)
    except NoFuelPlan as error:
        return RoutePlan(route, distance, len(candidates), [], None, None, str(error))
    return RoutePlan(route, distance, len(candidates), purchases, cost, remaining)


def promising_fuel_waypoint(plan, starting_fuel):
    """Screen nearby stations locally before using a single routing call.

    The round-trip air distance is a lower-bound estimate for this screening
    step. We never return that estimate as a road route or use it as final cost.
    """
    nearby = route_candidates(plan.route.coordinates, plan.distance, corridor_miles=4)
    on_route = [station for station in nearby if station.offset_miles <= CORRIDOR_MILES]
    best = None
    for station in nearby:
        if station.offset_miles <= CORRIDOR_MILES or not 0 < station.mile < plan.distance:
            continue
        if plan.cost is not None and not any(station.price < purchase[0].price for purchase in plan.purchases):
            continue
        offset = Decimal(str(round(station.offset_miles, 3)))
        inserted = replace(station, mile=station.mile + offset)
        detour_miles = 2 * offset
        after_detour = [
            replace(item, mile=item.mile + detour_miles) if item.mile > station.mile else item
            for item in on_route
        ]
        try:
            purchases, cost, _ = optimize(plan.distance + detour_miles, [*after_detour, inserted], starting_fuel)
        except NoFuelPlan:
            continue
        if not any(item is inserted for item, _, _ in purchases):
            continue
        # Avoid spending a routing call on savings smaller than the precision
        # of the off-route estimate.
        if plan.cost is not None and plan.cost - cost < Decimal("0.50"):
            continue
        score = (cost, offset)
        if best is None or score < best[0]:
            best = (score, station)
    return best[1] if best else None


def compare_routes(start, finish, starting_fuel, calls, *, max_extra_minutes=None):
    fastest = price_route(routing.directions(start, finish, calls), starting_fuel)
    options = [fastest]
    if fastest.cost == 0:
        comparison_status = "zero_cost_on_fastest"
    elif calls.snapshot()["total"] >= 2:
        # Leave the normal budget at two. Only two uncached geocodes can raise
        # the baseline request to three; they never trigger another route call.
        comparison_status = "provider_budget"
    else:
        station = promising_fuel_waypoint(fastest, starting_fuel)
        try:
            if station:
                point = (station.station.longitude, station.station.latitude)
                alternative = routing.directions(start, finish, calls, fuel_waypoint=point)
            else:
                alternative = routing.directions(start, finish, calls, preference="shortest")
        except routing.RouteProviderError:
            comparison_status = "alternative_unavailable"
        else:
            if alternative.coordinates == fastest.route.coordinates and alternative.distance_metres == fastest.route.distance_metres:
                comparison_status = "same_path"
            else:
                options.append(price_route(alternative, starting_fuel))
                comparison_status = "compared"
    time_limit = None if max_extra_minutes is None else fastest.route.duration_seconds + 60 * max_extra_minutes
    fits_time = [time_limit is None or option.route.duration_seconds <= time_limit for option in options]
    feasible = [option for option, allowed in zip(options, fits_time) if allowed and option.cost is not None]
    selected = min(feasible, key=lambda plan: (plan.cost, plan.route.duration_seconds), default=None)
    summaries = [option.summary(within_time_limit=allowed) for option, allowed in zip(options, fits_time)]
    return selected, summaries, comparison_status
