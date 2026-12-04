import hashlib
import json
import logging
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from django.core.cache import cache

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import routing
from .optimizer import MPG, RANGE
from .planning import compare_routes

logger = logging.getLogger("planner.trips")
PLAN_TTL_SECONDS = 1800
RECOVERY_TTL_SECONDS = 60


def _location(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 220:
        raise ValueError("Origin and destination must be US addresses or city/state strings.")
    return value.strip()


def _plan_key(request, origin, destination, starting_fuel):
    inputs = (request.scheme, request.get_host(), origin.casefold(), destination.casefold(),
              str(starting_fuel.normalize()))
    return "trip:v5:" + hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _cached_body(trip_key):
    plan_id = cache.get(trip_key)
    if plan_id is not None:
        return cache.get(f"map:{plan_id}")


def _json(data):
    return JsonResponse(data, json_dumps_params={"separators": (",", ":")})


def _plan_result(request, result):
    # The map submits a request ID, including in tabs opened before compact
    # responses were introduced. It needs the full geometry in either case.
    if request.GET.get("details") == "1" or request.headers.get("X-Route-Request-ID"):
        if isinstance(result, bytes):
            return HttpResponse(result, content_type="application/json")
        return _json(result)
    if isinstance(result, bytes):
        result = json.loads(result)
    stop_fields = ("name", "city", "state", "latitude", "longitude", "gallons_to_buy",
                   "price_per_gallon_usd", "cost_usd")
    return _json({
        "map_url": result["map_url"],
        "total_spent_usd": result["total_spent_usd"],
        "provider_calls": result["provider_calls"],
        "fuel_stops": [{field: stop[field] for field in stop_fields} for stop in result["fuel_stops"]],
    })


@require_POST
def plan_trip(request):
    try:
        if request.content_type != "application/json":
            return JsonResponse({"error": "Expected application/json."}, status=415)
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object.")
        origin, destination = (_location(body.get(field)) for field in ("origin", "destination"))
        gallons = body.get("starting_fuel_gallons")
        if gallons is None or (isinstance(gallons, str) and not gallons.strip()):
            raise ValueError("Enter the starting fuel in gallons.")
        try:
            starting_fuel = Decimal(str(gallons))
        except InvalidOperation:
            raise ValueError("Starting fuel must be between 0 and 50 gallons.") from None
        if not starting_fuel.is_finite() or not 0 <= starting_fuel <= RANGE / MPG:
            raise ValueError("Starting fuel must be between 0 and 50 gallons.")
        if origin.casefold() == destination.casefold():
            raise ValueError("Origin and destination must differ.")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        return JsonResponse({"error": str(error)}, status=400)

    key = _plan_key(request, origin, destination, starting_fuel)
    cache_only = request.headers.get("X-Route-Cache-Only")
    recovery_key = None
    if attempt_id := request.headers.get("X-Route-Request-ID"):
        try:
            recovery_key = f"recover:{key}:{UUID(attempt_id).hex}"
        except ValueError:
            return JsonResponse({"error": "Invalid route request ID."}, status=400)
    if cache_only == "preview":
        if recovery_key and (geometry := cache.get(f"preview:{recovery_key}")):
            return HttpResponse(geometry, content_type="application/json")
        return JsonResponse({"error": "The initial route is not ready."}, status=404)
    if cache_only == "1":
        if recovery_key and (saved_plan := _cached_body(recovery_key)):
            return _plan_result(request, saved_plan)
        return JsonResponse({"error": "The saved route is not ready."}, status=404)
    if cached_plan := _cached_body(key):
        logger.info("Trip plan served from cache external_calls=0")
        if recovery_key:
            cache.set(recovery_key, cache.get(key), RECOVERY_TTL_SECONDS)
        return _plan_result(request, cached_plan)

    calls = routing.ProviderCalls()
    try:
        start, finish = routing.geocode_trip(origin, destination, calls)
        def save_initial(plan):
            geometry = {"type": "LineString", "coordinates": plan.route.coordinates}
            cache.set(f"preview:{recovery_key}", _json(geometry).content, RECOVERY_TTL_SECONDS)

        selected, options, comparison_status = compare_routes(
            start, finish, starting_fuel, calls, on_initial_route=save_initial if recovery_key else None,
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
        "starting_fuel_gallons": float(starting_fuel),
        "fuel_consumed_gallons": float(distance / MPG),
        "ending_fuel_gallons": float(selected.remaining),
        "fuel_purchased_gallons": float(sum(gallons for _, gallons, _ in purchases)),
        "total_spent_usd": str(selected.cost),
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
            "starting_fuel_cost_included": False,
        },
    }
    # Encode the large GeoJSON once for subsequent identical requests and map views.
    plan_id = uuid4()
    result["map_url"] = request.build_absolute_uri(reverse("saved-route-map", kwargs={"plan_id": plan_id}))
    result["provider_calls"] = {"geocoding": 0, "routing": 0, "total": 0}
    warm_response = _json(result)
    cache.set(f"map:{plan_id}", warm_response.content, PLAN_TTL_SECONDS)
    if comparison_status != "provider_budget" and not cache.add(key, plan_id, PLAN_TTL_SECONDS):
        # A concurrent request may have finished first, or its map may have expired.
        existing = _cached_body(key)
        if existing is None:
            cache.set(key, plan_id, PLAN_TTL_SECONDS)
        else:
            result = json.loads(existing)
            plan_id = cache.get(key, plan_id)
    if recovery_key:
        cache.set(recovery_key, plan_id, RECOVERY_TTL_SECONDS)
    result["provider_calls"] = call_count
    return _plan_result(request, result)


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
