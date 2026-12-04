import csv
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from django.core.management.base import BaseCommand, CommandError

from planner.station_data import read_coordinates, read_prices

FEEDS = {
    "pilot": "pilot_flying_j",
    "loves": "loves_us",
    "ta": "travelcenters_of_america_us",
    "kwik": "kwik_trip",
}
BRANDS = {
    "pilot": r"^(?:PILOT\b|FLYING\s+J\b|ONE\s*9\b)",
    "loves": r"^LOVE'?S\b",
    "ta": r"^(?:TA\b|PETRO\b|TRAVELCENTERS\s+OF\s+AMERICA\b)",
    "kwik": r"^KWIK\s+(?:TRIP|STAR)\b",
}
REF = re.compile(r"#\s*(\d+)")
BASE = "https://data.alltheplaces.xyz/runs/latest/output"


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def load_feed(spider):
    response = requests.get(f"{BASE}/{spider}.geojson", timeout=(5, 25))
    response.raise_for_status()
    return response.json()["features"]


def index_locations(features, family):
    locations = defaultdict(set)
    for feature in features:
        properties = feature["properties"]
        geometry = feature.get("geometry") or {}
        if geometry.get("type") != "Point" or properties.get("addr:country") != "US":
            continue
        if family == "loves" and properties.get("brand") != "Love's":
            continue
        ref = str(properties.get("ref", ""))
        city = properties.get("addr:city")
        state = properties.get("addr:state")
        if not ref.isdigit() or not city or not state:
            continue
        longitude, latitude = geometry["coordinates"][:2]
        key = (int(ref), normalized(city), state.upper())
        locations[key].add((latitude, longitude))
    return locations


class Command(BaseCommand):
    help = "Match fuel stations with public chain directories by brand, store number, city and state."

    def add_arguments(self, parser):
        parser.add_argument("prices")
        parser.add_argument("output", type=Path)
        parser.add_argument("--seed", help="Optional previously verified coordinates to preserve.")

    def handle(self, *args, **options):
        records, _, _ = read_prices(options["prices"])
        matches = read_coordinates(options["seed"])
        seed_count = len(matches)
        try:
            with ThreadPoolExecutor(max_workers=len(FEEDS)) as executor:
                futures = {family: executor.submit(load_feed, spider) for family, spider in FEEDS.items()}
                indices = {family: index_locations(future.result(), family) for family, future in futures.items()}
        except (requests.RequestException, ValueError, KeyError) as error:
            raise CommandError("Could not load all chain directory feeds. Retry later.") from error
        for station in records.values():
            station_id = station["opis_id"]
            if station_id in matches:
                continue
            ref = REF.search(station["name"])
            if not ref:
                continue
            family = next((
                name for name, pattern in BRANDS.items()
                if re.match(pattern, station["name"], re.IGNORECASE)
            ), None)
            if family is None:
                continue
            key = (int(ref[1]), normalized(station["city"]), station["state"])
            coordinates = indices[family].get(key, set())
            if len(coordinates) == 1:
                latitude, longitude = next(iter(coordinates))
                matches[station_id] = (latitude, longitude, f"All The Places · {FEEDS[family]}")

        with options["output"].open("w", newline="", encoding="utf-8") as destination:
            writer = csv.writer(destination)
            writer.writerow(["opis_id", "latitude", "longitude", "source"])
            writer.writerows((station_id, *coordinates) for station_id, coordinates in sorted(matches.items()))
        self.stdout.write(f"Matched {len(matches) - seed_count} stations; {len(matches)} coordinates including seed.")
