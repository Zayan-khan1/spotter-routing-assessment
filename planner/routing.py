import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache

BASE_URL = "https://api.heigit.org"


class RouteProviderError(Exception):
    pass


class LocationNotFound(ValueError):
    pass


def _request(path, payload, *, method="GET"):
    if not settings.ROUTING_API_KEY:
        raise RouteProviderError("Set ROUTING_API_KEY to an openrouteservice key.")
    identity = json.dumps([method, path, payload], sort_keys=True)
    key = "ors:" + hashlib.sha256(identity.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return cached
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


def geocode(location):
    data = _request("/pelias/v1/search", {"text": location, "boundary.country": "USA", "size": 1})
    for feature in data.get("features", []):
        if feature.get("properties", {}).get("country_a") == "USA":
            return feature["geometry"]["coordinates"]
    raise LocationNotFound(f"No US match for {location!r}. Try including the state or ZIP code.")


def geocode_trip(origin, destination):
    # The two independent geocoding lookups can overlap on a cold request.
    with ThreadPoolExecutor(max_workers=2) as workers:
        start = workers.submit(geocode, origin)
        finish = workers.submit(geocode, destination)
        return start.result(), finish.result()


def directions(start, finish):
    # City centroids can be far from mapped roads. Allow snapping in one
    # request, with a finite bound so disconnected locations fail clearly.
    payload = {"coordinates": [start, finish], "radiuses": [3500, 3500], "instructions": False}
    data = _request("/openrouteservice/v2/directions/driving-car/geojson", payload, method="POST")
    try:
        feature = data["features"][0]
        coordinates = feature["geometry"]["coordinates"]
        distance = feature["properties"]["summary"]["distance"]
        if len(coordinates) < 2 or distance <= 0:
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise RouteProviderError("The provider returned no driveable route.") from error
    return coordinates, distance
