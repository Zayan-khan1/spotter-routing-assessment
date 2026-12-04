import hashlib
import json
import math
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Lock, local

import requests
from django.conf import settings
from django.core.cache import cache

from .places import find_place

BASE_URL = "https://api.heigit.org"
GEOCODE_PATH = "/pelias/v1/search"
DIRECTIONS_PATH = "/openrouteservice/v2/directions/driving-car/geojson"
MAX_PROVIDER_CALLS = 3
ENDPOINT_SNAP_METRES = 3500
_in_flight = {}
_in_flight_lock = Lock()
_connections = local()


class RouteProviderError(Exception):
    pass


class LocationNotFound(ValueError):
    pass


@dataclass
class ProviderCalls:
    geocoding: int = 0
    routing: int = 0
    _lock: Lock = field(default_factory=Lock, repr=False)

    def reserve(self, kind):
        with self._lock:
            if self.geocoding + self.routing >= MAX_PROVIDER_CALLS:
                raise RouteProviderError("The routing request budget was reached.")
            if kind == "geocoding":
                self.geocoding += 1
            else:
                self.routing += 1

    def snapshot(self):
        with self._lock:
            return {"geocoding": self.geocoding, "routing": self.routing,
                    "total": self.geocoding + self.routing}


@dataclass(frozen=True)
class Route:
    preference: str
    coordinates: list
    distance_metres: float
    duration_seconds: float


def _fetch(path, payload, method):
    # Requests sessions are thread-local so sequential calls can reuse their TLS
    # connection while parallel directions requests have independent sessions.
    if not hasattr(_connections, "session"):
        _connections.session = requests.Session()
    try:
        response = _connections.session.request(
            method, BASE_URL + path,
            headers={"Authorization": settings.ROUTING_API_KEY}, timeout=(3, 12),
            allow_redirects=False,
            **({"params": payload} if method == "GET" else {"json": payload}),
        )
        if response.is_redirect:
            raise RouteProviderError("The routing provider redirected the request.")
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as error:
        raise RouteProviderError("The routing provider could not complete the request.") from error


def _request(path, payload, calls, *, method="GET"):
    identity = json.dumps([method, path, payload], sort_keys=True)
    key = "ors:" + hashlib.sha256(identity.encode()).hexdigest()
    with _in_flight_lock:
        pending = _in_flight.get(key)
        if pending is None:
            cached = cache.get(key)
            if cached is not None:
                return cached
            if not settings.ROUTING_API_KEY:
                raise RouteProviderError("Set ROUTING_API_KEY to an openrouteservice key.")
            calls.reserve("geocoding" if path == GEOCODE_PATH else "routing")
            _in_flight[key] = future = Future()
    if pending is not None:
        return pending.result()
    try:
        data = _fetch(path, payload, method)
        cache.set(key, data, 3600)
        future.set_result(data)
        return data
    except BaseException as error:
        # Wake waiters even when the owner is interrupted. Later requests may retry.
        future.set_exception(error)
        raise
    finally:
        with _in_flight_lock:
            del _in_flight[key]


def geocode(location, calls):
    local = find_place(location)
    if local is not None:
        return local
    data = _request(GEOCODE_PATH, {"text": location, "boundary.country": "USA", "size": 1}, calls)
    for feature in data.get("features", []):
        if feature.get("properties", {}).get("country_a") == "USA":
            return feature["geometry"]["coordinates"]
    raise LocationNotFound(f"No US match for {location!r}. Try including the state or ZIP code.")


def geocode_trip(origin, destination, calls):
    start = find_place(origin)
    if start is not None:
        return start, geocode(destination, calls)
    finish = find_place(destination)
    if finish is not None:
        return geocode(origin, calls), finish
    # Only two remote lookups benefit from a thread pool.
    with ThreadPoolExecutor(max_workers=2) as workers:
        start = workers.submit(geocode, origin, calls)
        finish = workers.submit(geocode, destination, calls)
        return start.result(), finish.result()


def directions(start, finish, calls, *, preference="fastest", fuel_waypoints=()):
    # Some city reference points are more than 350 m from a mapped road.
    waypoints = [start, *fuel_waypoints, finish]
    radiuses = [ENDPOINT_SNAP_METRES, *([350] * len(fuel_waypoints)), ENDPOINT_SNAP_METRES]
    payload = {"coordinates": waypoints, "radiuses": radiuses,
               "instructions": False, "preference": preference}
    data = _request(DIRECTIONS_PATH, payload, calls, method="POST")
    try:
        feature = data["features"][0]
        coordinates = feature["geometry"]["coordinates"]
        summary = feature["properties"]["summary"]
        distance = float(summary["distance"])
        duration = float(summary["duration"])
        if not (len(coordinates) >= 2 and math.isfinite(distance) and distance > 0
                and math.isfinite(duration) and duration > 0):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise RouteProviderError("The provider returned no driveable route.") from error
    label = "fuel_waypoint" if fuel_waypoints else preference
    return Route(label, coordinates, distance, duration)
