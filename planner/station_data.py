import csv
from decimal import Decimal, InvalidOperation


def read_prices(path):
    """Select the lowest listed price for duplicate rows at the same location."""
    records = {}
    conflicts = set()
    invalid = 0
    with open(path, encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            try:
                station_id = int(row["OPIS Truckstop ID"])
                price = Decimal(row["Retail Price"]).quantize(Decimal("0.00000001"))
                if not price.is_finite() or price <= 0 or station_id <= 0:
                    raise ValueError
                value = {
                    "opis_id": station_id,
                    "name": row["Truckstop Name"].strip(),
                    "address": row["Address"].strip(),
                    "city": row["City"].strip(),
                    "state": row["State"].strip().upper(),
                    "rack_id": row["Rack ID"].strip(),
                    "price": price,
                }
            except (ValueError, InvalidOperation):
                invalid += 1
                continue
            if station_id in records:
                previous = records[station_id]
                if any(previous[field].casefold() != value[field].casefold() for field in ("address", "city", "state")):
                    conflicts.add(station_id)
                if previous["price"] <= price:
                    continue
            records[station_id] = value
    for station_id in conflicts:
        del records[station_id]
    return records, len(conflicts), invalid


def read_coordinates(path):
    coordinates = {}
    if path is None:
        return coordinates
    with open(path, encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            latitude, longitude = float(row["latitude"]), float(row["longitude"])
            if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                raise ValueError("Station coordinate out of bounds.")
            source_name = row["source"].strip()
            if not source_name:
                raise ValueError("Each coordinate needs a source.")
            coordinates[int(row["opis_id"])] = (latitude, longitude, source_name)
    return coordinates
