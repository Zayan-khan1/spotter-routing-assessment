"""Build the local city/state index from the 2025 US Census Places Gazetteer."""

import argparse
import csv
import gzip
import io
import re
from pathlib import Path
from zipfile import ZipFile

LEGAL_SUFFIX = re.compile(
    r"\s+(?:city and borough|metropolitan government|unified government|"
    r"consolidated government|urban county|municipality|plantation|borough|"
    r"village|town|city|CDP)(?: \(balance\))?$",
    re.IGNORECASE,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gazetteer_zip", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--states-zip", type=Path, help="Optional US Census States Gazetteer ZIP.")
    args = parser.parse_args()
    with ZipFile(args.gazetteer_zip) as archive:
        source_name, = (name for name in archive.namelist() if name.endswith(".txt"))
        with io.TextIOWrapper(archive.open(source_name), encoding="utf-8-sig") as source:
            rows = [
                (LEGAL_SUFFIX.sub("", row["NAME"]), row["USPS"], row["INTPTLAT"], row["INTPTLONG"])
                for row in csv.DictReader(source, delimiter="|")
            ]
    with args.output.open("wb") as output:
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8", newline="") as destination:
                writer = csv.writer(destination)
                writer.writerow(("city", "state", "latitude", "longitude"))
                writer.writerows(rows)
    print(f"Wrote {len(rows)} US Census places to {args.output}")
    if args.states_zip:
        states_output = args.output.with_name("us_states.csv")
        with ZipFile(args.states_zip) as archive:
            source_name, = (name for name in archive.namelist() if name.endswith(".txt"))
            with io.TextIOWrapper(archive.open(source_name), encoding="utf-8-sig") as source:
                states = list(csv.DictReader(source, delimiter="|"))
        with states_output.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output, lineterminator="\n")
            writer.writerow(("state", "usps", "latitude", "longitude"))
            writer.writerows((state["NAME"], state["USPS"], state["INTPTLAT"], state["INTPTLONG"]) for state in states)
        print(f"Wrote {len(states)} US Census states and equivalents to {states_output}")


if __name__ == "__main__":
    main()
