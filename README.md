# Spotter Backend Django Engineer Assessment

A Django API that compares US driving routes by estimated fuel cost and finds where and how much to refuel on each route. The map at `/` renders the route geometry and the same fuel stops returned by the API.

## Run locally

Use Python 3.12, a virtual environment, and a running PostgreSQL instance. Place the assessment CSV in the repository root.

1. Create a free openrouteservice key at [HeiGIT](https://account.heigit.org/).
2. Create an empty PostgreSQL database for the app, for example `createdb -h 127.0.0.1 -U your_postgres_user fuelroute`. The configured database role must be able to run migrations. To run Django's tests, it also needs permission to create a test database.
3. Copy `.env.example` to `.env`. Set `ROUTING_API_KEY` and the PostgreSQL connection values.
4. Run:

   ```sh
   python3 -m venv .venv
   . .venv/bin/activate
   python -m pip install -r requirements.txt
   set -a
   . ./.env
   set +a
   python manage.py migrate
   python manage.py enrich_stations fuel-prices-for-be-assessment.csv data/chain_coordinates.csv --seed data/demo_stations.csv
   python manage.py import_stations fuel-prices-for-be-assessment.csv --coordinates data/chain_coordinates.csv
   python manage.py runserver
   ```

Open the map at `http://localhost:8000/`. After the data is imported, you can restart the app without rerunning the enrichment or import.

## API

Send a JSON POST to `/api/v1/trips/plan/`. Import `postman_collection.json` for ready-made requests.

```sh
curl -sS http://localhost:8000/api/v1/trips/plan/ \
  -H 'Content-Type: application/json' \
  -d '{"origin":"Oklahoma City, OK","destination":"Indianapolis, IN","starting_fuel_gallons":50}'
```

The response contains the selected route as GeoJSON, distance and estimated driving time, fuel purchases by stop, remaining fuel, and total spent in USD. `route_comparison` explains the selection and `provider_calls` reports real external requests. Open the returned `map_url` to display that exact result without another routing call. Map links expire after 30 minutes and are held by the running server process. Invalid input returns 400, an unresolved address or infeasible fuel plan returns 422, and an unavailable provider returns 502.

## Starting fuel and cost

The assignment specifies a 500-mile range and 10 MPG. It leaves the starting fuel open, so the API assumes a full **50-gallon tank** by default (500 ÷ 10). To override that assumption, send `starting_fuel_gallons` between **0 and 50**.

`total_spent_usd` is the amount paid at recommended stops during the trip. It excludes the value of fuel already in the tank. A trip within range of the starting fuel can therefore report **$0.00 spent** even though `fuel_consumed_gallons` is greater than zero.

## Routing and optimization

- Recognized city/state pairs and full state names in the bundled [2025 US Census Gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2025.html) resolve locally. Full addresses and unknown places use openrouteservice geocoding. The index uses representative points for cities and states. Use a street address when the exact departure point matters. `scripts/build_place_index.py` reproduces the index from the national places and states ZIP files.
- When fuel could be needed, the planner prices the fastest route. If a routing call remains, it screens stations within four miles of that route for potential savings or a feasible stop. It asks openrouteservice for a real road route through the most promising station. If no station passes the screen, it requests the shortest-distance route. If that route has a fuel gap and a provider call remains, it can validate a route through a nearby station to bridge the gap. The planner selects the lowest estimated fuel cost among feasible routes and uses driving time to break ties. The map shows mileage and driving time for each option and identifies fuel gaps in the mapped station data.
- The hosted [openrouteservice API](https://giscience.github.io/openrouteservice/hosted-api-restrictions) limits its built-in alternative-route search to 100 km, so the planner requests and prices additional road routes using the returned geometry and mileage. It does not claim to search every possible road or detour. If the fastest route needs no fuel purchase, it is already optimal for the purchase objective.
- A cold city/state request ordinarily uses one or two provider calls. It may use a third to verify a detour around a fuel gap. One uncached location plus one local endpoint uses up to three. Two uncached locations use three, leaving only the fastest route to price. Geocodes and route geometries are cached for an hour. Successful plans are cached for 30 minutes by origin, destination, and starting fuel, so an identical retry returns the same price and route comparison. Cached plans and saved map views use zero provider calls. Map tiles are loaded separately by the browser.
- The import stores station identity and decimal pricing in the configured database. Identical locations sharing an OPIS ID are combined using their lowest listed retail price, and IDs with contradictory locations are reported for review. The CSV is a supplied price snapshot.
- A bounding-box query and a spatial tree find candidate stations. The final plan uses the half-mile corridor along each returned road route. The wider search only selects a possible waypoint for the second routing request. Station locations are projected onto route segments and converted to cumulative route miles.
- Given those fixed station positions, buy enough to reach the next strictly cheaper station if it is within range. Otherwise fill up, capped by the remaining distance. A monotonic stack finds the next cheaper stop in linear time after sorting. The optimizer enforces 500 miles at 10 MPG on the modeled route. Off-route access mileage, truck-specific road restrictions, and a minimum arrival reserve are outside that model. The response exposes the air-distance offset for each selected stop.

## Station coordinate coverage

The assessment CSV has no coordinates, and most addresses use interstate exits or intersections. The included `data/demo_stations.csv` contains six locations matched by Pilot/Flying J store number and city against the operator's public locator. Prices come entirely from the supplied CSV. The recommended `enrich_stations` command expands coverage by matching the supplied CSV against [All The Places](https://www.alltheplaces.xyz/). It joins four public chain directories on brand, store number, city and state, rejects ambiguous matches, and keeps the operator-verified seed records. One live run produced 1,493 matches across 44 states. The import retains unlocated records and excludes them from planning. If a route has a gap in dataset coverage, it returns an infeasible result and candidate count rather than inventing a location.

If the public feeds are temporarily unavailable, the six verified seed rows are enough to demonstrate the Oklahoma City–Indianapolis corridor. Pass `--coordinates data/demo_stations.csv` to the import command.

To widen coverage, use a coordinate file with columns `opis_id,latitude,longitude,source`. For conventional street addresses, an optional command imports exact matches from the [US Census batch geocoder](https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html/):

```sh
python manage.py census_station_coordinates fuel-prices-for-be-assessment.csv data/census.csv --state OK
```

Merge any reviewed matches with your coordinate CSV and import the combined file. Highway exit descriptions typically require matching to a reliable station directory or map feature. City centroids are unsuitable as stop locations.

Locator references: [Ardmore](https://pilotcompany.com/locations/us/ok/ardmore/2450-cooper-dr), [Tulsa](https://pilotcompany.com/locations/us/ok/tulsa/121-n-129th-e-ave), [Joplin #317](https://pilotcompany.com/locations/us/mo/joplin/4500-hwy-43), [Joplin #669](https://pilotcompany.com/locations/us/mo/joplin/11570-hwy-ff), [Springfield](https://pilotcompany.com/locations/us/mo/springfield/4939-w-chestnut-expy), and [Effingham](https://pilotcompany.com/locations/us/il/effingham/1701-w-evergreen-ave).

## Verification

`python manage.py test` covers reachability, purchase quantities, route comparison, request budgets, caching, and serving the saved map. The API tests use mocked provider responses and PostgreSQL station records. The tests do not need an API key.

The duration estimate comes from openrouteservice. It excludes refueling time, and fuel costs use the supplied price snapshot. Cold response times depend on provider latency and route length.
