import csv
import io
import re

import requests
from django.core.management.base import BaseCommand, CommandError

from planner.station_data import read_prices

ENDPOINT = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
STREET_ADDRESS = re.compile(r"^\d+[A-Za-z]?\s+\D")


class Command(BaseCommand):
    help = "Resolve conventional US street addresses through Census batch geocoding."

    def add_arguments(self, parser):
        parser.add_argument("prices")
        parser.add_argument("output")
        parser.add_argument("--state", action="append", help="Repeat to limit to selected state codes.")

    def handle(self, *args, **options):
        records, _, _ = read_prices(options["prices"])
        states = {state.upper() for state in options["state"] or []}
        candidates = [
            row for row in records.values()
            if STREET_ADDRESS.match(row["address"]) and (not states or row["state"] in states)
        ]
        results = []
        for offset in range(0, len(candidates), 500):
            batch = candidates[offset:offset + 500]
            payload = io.StringIO()
            writer = csv.writer(payload)
            for row in batch:
                writer.writerow([row["opis_id"], row["address"], row["city"], row["state"], ""])
            try:
                response = requests.post(
                    ENDPOINT, data={"benchmark": "Public_AR_Current"},
                    files={"addressFile": ("stations.csv", payload.getvalue(), "text/csv")},
                    timeout=(5, 120),
                )
                response.raise_for_status()
            except requests.RequestException as error:
                raise CommandError("Census geocoding failed. Retry or narrow the states.") from error
            for row in csv.reader(io.StringIO(response.text)):
                if len(row) > 5 and row[2:4] == ["Match", "Exact"]:
                    longitude, latitude = row[5].split(",")
                    results.append([int(row[0]), latitude, longitude, "US Census Geocoder exact address match"])
        with open(options["output"], "w", newline="", encoding="utf-8") as output:
            writer = csv.writer(output)
            writer.writerow(["opis_id", "latitude", "longitude", "source"])
            writer.writerows(results)
        self.stdout.write(f"Geocoded {len(results)} of {len(candidates)} eligible addresses.")
