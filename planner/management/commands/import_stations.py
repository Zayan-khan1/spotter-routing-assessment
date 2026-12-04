from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from planner.models import Station
from planner.station_data import read_coordinates, read_prices


class Command(BaseCommand):
    help = "Import Spotter fuel prices and optionally attach verified station coordinates."

    def add_arguments(self, parser):
        parser.add_argument("prices")
        parser.add_argument("--coordinates")

    def handle(self, *args, **options):
        try:
            records, conflicts, invalid = read_prices(options["prices"])
            coordinates = read_coordinates(options["coordinates"])
        except (OSError, KeyError, ValueError) as error:
            raise CommandError(str(error)) from error
        stations = []
        for station_id, record in records.items():
            latitude, longitude, source = coordinates.get(station_id, (None, None, ""))
            stations.append(Station(
                **record, latitude=latitude, longitude=longitude, coordinate_source=source,
            ))
        with transaction.atomic():
            Station.objects.bulk_create(
                stations, batch_size=500, update_conflicts=True, unique_fields=["opis_id"],
                update_fields=["name", "address", "city", "state", "rack_id", "price",
                               "latitude", "longitude", "coordinate_source"],
            )
        located = sum(station.latitude is not None for station in stations)
        self.stdout.write(
            f"Imported {len(stations)} stations ({located} geocoded); "
            f"skipped {conflicts} IDs with conflicting locations and {invalid} invalid rows."
        )
