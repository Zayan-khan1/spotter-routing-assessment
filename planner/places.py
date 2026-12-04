import csv
import gzip
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

INDEX_PATH = Path(__file__).resolve().parent.parent / "data" / "us_places.csv.gz"
STATE_INDEX_PATH = INDEX_PATH.with_name("us_states.csv")
# The Gazetteer point for the city and county is offshore. Use City Hall.
ROAD_ACCESS_POINTS = {("sanfrancisco", "CA"): (-122.419, 37.7793)}


def normalize(value):
    ascii_name = unicodedata.normalize("NFKD", value.casefold())
    return re.sub(r"[^a-z0-9]", "", ascii_name)


@lru_cache(maxsize=1)
def _places():
    # Ambiguous names stay marked as such and are resolved by the live geocoder.
    places = {}
    with gzip.open(INDEX_PATH, "rt", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            city = normalize(row["city"])
            point = ROAD_ACCESS_POINTS.get((city, row["state"]))
            if point is None:
                point = (float(row["longitude"]), float(row["latitude"]))
            for key in ((city, row["state"]), (city, None)):
                if key not in places:
                    places[key] = point
                elif places[key] != point:
                    places[key] = None
    return places


@lru_cache(maxsize=1)
def _states():
    states = {}
    with STATE_INDEX_PATH.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            point = (float(row["longitude"]), float(row["latitude"]))
            state = (row["usps"], point)
            states[normalize(row["state"])] = state
            states[row["usps"].casefold()] = state
    return states


def find_place(location):
    words = location.replace(",", " ").casefold().split()
    name = normalize(location)
    states = _states()
    if state := states.get(name):
        return state[1]
    places = _places()
    # Try the longest state suffix first (e.g. West Virginia before Virginia).
    for split in range(1, len(words)):
        state = states.get(normalize(" ".join(words[split:])))
        if state:
            return places.get((normalize(" ".join(words[:split])), state[0]))
    return places.get((name, None))
