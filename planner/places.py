import csv
import gzip
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

INDEX_PATH = Path(__file__).resolve().parent.parent / "data" / "us_places.csv.gz"
STATE_INDEX_PATH = INDEX_PATH.with_name("us_states.csv")
CITY_STATE = re.compile(r"(.+?)[,\s]+([A-Za-z]{2})")


def normalize(value):
    ascii_name = unicodedata.normalize("NFKD", value.casefold())
    return re.sub(r"[^a-z0-9]", "", ascii_name)


@lru_cache(maxsize=1)
def _places():
    # Ambiguous names stay marked as such and are resolved by the live geocoder.
    places = {}
    with gzip.open(INDEX_PATH, "rt", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            key = (normalize(row["city"]), row["state"])
            point = (float(row["longitude"]), float(row["latitude"]))
            if key not in places:
                places[key] = point
            elif places[key] != point:
                places[key] = None
    return places


@lru_cache(maxsize=1)
def _states():
    with STATE_INDEX_PATH.open(encoding="utf-8", newline="") as source:
        return {
            normalize(row["state"]): (float(row["longitude"]), float(row["latitude"]))
            for row in csv.DictReader(source)
        }


def find_place(location):
    match = CITY_STATE.fullmatch(location.strip())
    if match:
        city, state = match.groups()
        if point := _places().get((normalize(city), state.upper())):
            return point
    return _states().get(normalize(location))
