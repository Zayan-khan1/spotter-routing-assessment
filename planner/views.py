import hashlib
import json
import logging
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.core.cache import cache

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import routing
from .geometry import nearest_priced_station
from .optimizer import MPG, RANGE
from .planning import compare_routes

logger = logging.getLogger("planner.trips")
PLAN_TTL_SECONDS = 1800


def _location(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 220:
        raise ValueError("Origin and destination must be US addresses or city/state strings.")
    return value.strip()


def _plan_key(request, origin, destination, starting_fuel, fuel_mode):
    inputs = (request.scheme, request.get_host(), origin.casefold(), destination.casefold(),
              str(starting_fuel.normalize()), fuel_mode)
    return "trip:v3:" + hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _cached_body(trip_key):
    plan_id = cache.get(trip_key)
    if plan_id is not None:
        return cache.get(f"map:{plan_id}")


def _json(data, *, status=200):
    return JsonResponse(data, status=status, json_dumps_params={"separators": (",", ":")})


@require_POST
def plan_trip(request):
    try:
        if request.content_type != "application/json":
            return JsonResponse({"error": "Expected application/json."}, status=415)
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object.")
        origin, destination = (_location(body.get(field)) for field in ("origin", "destination"))
        tank_capacity = RANGE / MPG
        starting_fuel = Decimal(str(body.get("starting_fuel_gallons", tank_capacity)))
        if not starting_fuel.is_finite() or not 0 <= starting_fuel <= tank_capacity:
            raise ValueError("Starting fuel must be between 0 and 50 gallons.")
        default_mode = "full_tank" if starting_fuel == tank_capacity else "custom_tank"
        fuel_mode = body.get("fuel_cost_mode", default_mode)
        if fuel_mode not in ("full_tank", "custom_tank", "all_fuel_used"):
            raise ValueError("Fuel cost mode must be full_tank, custom_tank, or all_fuel_used.")
        if fuel_mode == "full_tank" and starting_fuel != tank_capacity:
            raise ValueError("Full-tank mode requires 50 gallons of starting fuel.")
        if origin.casefold() == destination.casefold():
            raise ValueError("Origin and destination must differ.")
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, ValueError) as error:
        return JsonResponse({"error": str(error)}, status=400)

    calls = routing.ProviderCalls()
    key = _plan_key(request, origin, destination, starting_fuel, fuel_mode)
    if cached_plan := _cached_body(key):
        logger.info("Trip plan served from cache external_calls=0")
        return HttpResponse(cached_plan, content_type="application/json")

    try:
        start, finish = routing.geocode_trip(origin, destination, calls)
        include_starting_cost = fuel_mode == "all_fuel_used"
        price_reference = None
        if include_starting_cost and starting_fuel > 0:
            price_reference = nearest_priced_station(start)
            if price_reference is None:
                return _json({"error": "No mapped station is available to price starting fuel.",
                              "provider_calls": calls.snapshot()}, status=422)
        starting_price = price_reference.price if price_reference else Decimal(0)
        selected, options, comparison_status = compare_routes(
            start, finish, starting_fuel, calls, starting_fuel_price=starting_price,
        )
    except routing.LocationNotFound as error:
        return JsonResponse({"error": str(error), "provider_calls": calls.snapshot()}, status=422)
    except routing.RouteProviderError as error:
        return JsonResponse({"error": str(error), "provider_calls": calls.snapshot()}, status=502)

    comparison = {
        "status": comparison_status,
        "selected_preference": selected.route.preference if selected else None,
        "options": options,
    }
    call_count = calls.snapshot()
    logger.info(
        "Trip plan status=%s comparison=%s external_calls=%s options=%s",
        "ok" if selected else "infeasible", comparison_status, call_count["total"],
        [(option["preference"], option["distance_miles"], option["total_spent_usd"], option["duration_minutes"])
         for option in options],
    )
    if selected is None:
        return JsonResponse({
            "error": options[0]["error"],
            "distance_miles": options[0]["distance_miles"],
            "candidate_station_count": options[0]["candidate_station_count"],
            "route_comparison": comparison,
            "provider_calls": call_count,
            "note": "A plan can only use stations with imported coordinates.",
        }, status=422)

    distance = selected.distance
    purchases = selected.purchases
    result = {
        "origin": origin,
        "destination": destination,
        "distance_miles": float(distance),
        "route": {"type": "LineString", "coordinates": selected.route.coordinates},
        "duration_minutes": round(selected.route.duration_seconds / 60, 1),
        "route_comparison": comparison,
        "fuel_cost_mode": fuel_mode,
        "starting_fuel_gallons": float(starting_fuel),
        "starting_fuel_used_gallons": float(min(distance / MPG, starting_fuel)),
        "fuel_consumed_gallons": float(distance / MPG),
        "ending_fuel_gallons": float(selected.remaining),
        "fuel_purchased_gallons": float(sum(gallons for _, gallons, _ in purchases)),
        "total_spent_usd": str(selected.cost),
        "starting_fuel_cost_usd": str(selected.starting_fuel_value(starting_fuel, starting_price)),
        "total_fuel_cost_usd": str(selected.total_fuel_cost(starting_fuel, starting_price)),
        "starting_fuel_price_reference": {
            "station_id": price_reference.opis_id,
            "name": price_reference.name,
            "city": price_reference.city,
            "state": price_reference.state,
            "price_per_gallon_usd": str(price_reference.price),
        } if price_reference else None,
        "fuel_stops": [
            {
                "station_id": item.station.opis_id,
                "name": item.station.name,
                "address": item.station.address,
                "city": item.station.city,
                "state": item.station.state,
                "latitude": item.station.latitude,
                "longitude": item.station.longitude,
                "coordinate_source": item.station.coordinate_source,
                "route_mile": float(item.mile),
                "off_route_miles": round(item.offset_miles, 3),
                "gallons_to_buy": float(gallons),
                "price_per_gallon_usd": str(item.price),
                "cost_usd": str(amount.quantize(Decimal("0.01"))),
            }
            for item, gallons, amount in purchases
        ],
        "assumptions": {
            "maximum_range_miles": 500,
            "miles_per_gallon": 10,
            "station_access_miles_included": False,
            "starting_fuel_cost_included": include_starting_cost,
        },
    }
    # Encode the large GeoJSON once for subsequent identical requests and map views.
    plan_id = uuid4()
    result["map_url"] = request.build_absolute_uri(reverse("saved-route-map", kwargs={"plan_id": plan_id}))
    result["provider_calls"] = {"geocoding": 0, "routing": 0, "total": 0}
    warm_response = _json(result)
    cache.set(f"map:{plan_id}", warm_response.content, PLAN_TTL_SECONDS)
    if not cache.add(key, plan_id, PLAN_TTL_SECONDS):
        # A concurrent request may have finished first, or its map may have expired.
        existing = _cached_body(key)
        if existing is None:
            cache.set(key, plan_id, PLAN_TTL_SECONDS)
        else:
            result = json.loads(existing)
    result["provider_calls"] = call_count
    return _json(result)


@require_GET
def route_map(request):
    return render(request, "planner/map.html")


@require_GET
def saved_route_map(request, plan_id):
    result = cache.get(f"map:{plan_id}")
    if isinstance(result, bytes):
        result = json.loads(result)
    return render(request, "planner/map.html", {"saved_plan": result, "plan_expired": result is None},
                  status=200 if result is not None else 404)
