from dataclasses import dataclass, replace
from decimal import Decimal

from django.db.models import Min

from . import routing
from .geometry import CORRIDOR_MILES, METRES_PER_MILE, RouteGeometry
from .models import Station
from .optimizer import CENT, MPG, RANGE, Candidate, NoFuelPlan, optimize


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

    def starting_fuel_value(self, starting_fuel, price):
        return (min(self.distance / MPG, starting_fuel) * price).quantize(CENT)

    def total_fuel_cost(self, starting_fuel, price):
        return self.cost + self.starting_fuel_value(starting_fuel, price)

    def summary(self, starting_fuel, price):
        return {
            "preference": self.route.preference,
            "distance_miles": float(self.distance),
            "duration_minutes": round(self.route.duration_seconds / 60, 1),
            "fuel_feasible": self.cost is not None,
            "total_spent_usd": str(self.cost) if self.cost is not None else None,
            "total_fuel_cost_usd": str(self.total_fuel_cost(starting_fuel, price)) if self.cost is not None else None,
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


def promising_fuel_waypoint(plans, starting_fuel):
    """Rank single-stop side trips before asking for their actual road geometry.

    The screen models an out-and-back excursion from the base road. Distances
    and prices from this model never appear in the returned driving plan.
    """
    floor = Station.objects.filter(latitude__isnull=False, longitude__isnull=False).aggregate(price=Min("price"))["price"]
    if floor is None:
        return None
    best_cost = min((plan.cost for plan in plans if plan.cost is not None), default=None)
    best = None
    for plan in plans:
        # A single off-route station must be reachable from the base path on
        # one tank. Every extra mile increases the amount of fuel needed.
        radius = RANGE
        if best_cost is not None:
            affordable_miles = (starting_fuel + best_cost / floor) * MPG
            radius = min(radius, (affordable_miles - plan.distance) / 2)
        if radius <= CORRIDOR_MILES:
            continue
        on_route_floor = min((site.price for site in plan.stations), default=None)
        for station in plan.geometry.candidates(radius):
            if station.offset_miles <= CORRIDOR_MILES:
                continue
            offset = Decimal(str(round(station.offset_miles, 3)))
            extra = 2 * offset
            distance = plan.distance + extra
            min_price = min(on_route_floor, station.price) if on_route_floor is not None else station.price
            cost_floor = max(Decimal(0), distance / MPG - starting_fuel) * min_price
            if best_cost is not None and cost_floor >= best_cost:
                continue
            inserted = replace(station, mile=station.mile + offset)
            shifted = [replace(site, mile=site.mile + extra) if site.mile > station.mile else site
                       for site in plan.stations]
            try:
                purchases, cost, _ = optimize(distance, [*shifted, inserted], starting_fuel)
            except NoFuelPlan:
                continue
            if best_cost is not None and cost >= best_cost:
                continue
            if any(site is inserted for site, _, _ in purchases):
                best_cost = cost
                best = inserted.station
    return (best.longitude, best.latitude) if best is not None else None


def compare_routes(start, finish, starting_fuel, calls, *, starting_fuel_price=Decimal(0)):
    fastest = price_route(routing.directions(start, finish, calls), starting_fuel)
    options = [fastest]
    status = "provider_budget"
    if fastest.cost == 0 and starting_fuel_price == 0:
        status = "zero_cost_on_fastest"
    elif calls.snapshot()["total"] < routing.MAX_PROVIDER_CALLS:
        try:
            shortest = routing.directions(start, finish, calls, preference="shortest")
        except routing.RouteProviderError:
            status = "alternative_unavailable"
        else:
            if shortest.coordinates == fastest.route.coordinates and shortest.distance_metres == fastest.route.distance_metres:
                status = "same_path"
            else:
                options.append(price_route(shortest, starting_fuel))
                status = "compared"
        if calls.snapshot()["total"] < routing.MAX_PROVIDER_CALLS and all(plan.cost != 0 for plan in options):
            waypoint = promising_fuel_waypoint(options, starting_fuel)
            if waypoint:
                try:
                    route = routing.directions(start, finish, calls, preference="shortest", fuel_waypoint=waypoint)
                except routing.RouteProviderError:
                    pass  # The optional detour cannot invalidate a confirmed baseline.
                else:
                    if all(route.coordinates != plan.route.coordinates for plan in options):
                        options.append(price_route(route, starting_fuel))
                        status = "compared"

    selected = min((plan for plan in options if plan.cost is not None),
                   key=lambda plan: (plan.total_fuel_cost(starting_fuel, starting_fuel_price),
                                     plan.route.duration_seconds), default=None)
    return selected, [plan.summary(starting_fuel, starting_fuel_price) for plan in options], status
