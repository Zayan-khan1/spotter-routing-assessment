import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Lock

import requests
from django.conf import settings
from django.core.cache import cache

from .places import find_place

BASE_URL = "https://api.heigit.org"
GEOCODE_PATH = "/pelias/v1/search"
DIRECTIONS_PATH = "/openrouteservice/v2/directions/driving-car/geojson"
MAX_PROVIDER_CALLS = 3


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


def _request(path, payload, calls, *, method="GET"):
    identity = json.dumps([method, path, payload], sort_keys=True)
    key = "ors:" + hashlib.sha256(identity.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return cached
    if not settings.ROUTING_API_KEY:
        raise RouteProviderError("Set ROUTING_API_KEY to an openrouteservice key.")
    calls.reserve("geocoding" if path == GEOCODE_PATH else "routing")
    try:
        response = requests.request(
            method, BASE_URL + path,
            headers={"Authorization": settings.ROUTING_API_KEY}, timeout=(3, 12),
            **({"params": payload} if method == "GET" else {"json": payload}),
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        raise RouteProviderError("The routing provider could not complete the request.") from error
    cache.set(key, data, 3600)
    return data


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
    # The two independent geocoding lookups can overlap on a cold request.
    with ThreadPoolExecutor(max_workers=2) as workers:
        start = workers.submit(geocode, origin, calls)
        finish = workers.submit(geocode, destination, calls)
        return start.result(), finish.result()


def directions(start, finish, calls, *, preference="fastest", fuel_waypoint=None):
    # Some city reference points are more than 350 m from a mapped road.
    waypoints = [start, fuel_waypoint, finish] if fuel_waypoint else [start, finish]
    radiuses = [3500, 350, 3500] if fuel_waypoint else [3500, 3500]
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
    label = "fuel_waypoint" if fuel_waypoint else preference
    return Route(label, coordinates, distance, duration)
