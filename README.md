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

The 500-mile range and 10 MPG imply a 50-gallon tank. Select a `fuel_cost_mode`:

| Mode | Starting tank | Cost basis |
| --- | --- | --- |
| `full_tank` (default) | 50 gallons | Purchases during the trip |
| `custom_tank` | Supply `starting_fuel_gallons` from 0 to 50 | Purchases during the trip |
| `all_fuel_used` | 50 gallons by default, with an optional override | Purchases plus the value of starting fuel consumed |

Requests that supply fewer than 50 starting gallons without a mode use `custom_tank`. `total_spent_usd` reports purchases in every mode. `total_fuel_cost_usd` is the amount used to compare routes. In `all_fuel_used` mode, the planner uses the nearest geocoded station in the supplied price data by straight-line distance. It reports the reference station, its gallon price, the starting gallons used and their estimated value. Starting fuel left at arrival is excluded.

## Routing and optimization

- City and state pairs, full state names, and unambiguous bare city names in the bundled [2025 US Census Gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2025.html) resolve locally. Ambiguous names and street addresses use openrouteservice geocoding. The index uses representative points for cities and states. Use a street address for a specific departure point. `scripts/build_place_index.py` reproduces the index from the national places and states ZIP files.
- The planner prices the fastest route first. In purchases-only mode, a trip within the starting tank range needs no station search and spends $0. If fuel is needed and the request budget permits, the planner prices the distance-focused route as well. It selects the lowest estimated fuel cost and uses driving time to break ties. It applies no maximum trip distance or driving time.
- When another request is available, the planner screens single-station detours along both road options. The screen estimates an out-and-back visit using straight-line distances, prices from the CSV, and the available fuel. It checks promising stops with openrouteservice and prices the resulting road geometry before selection. The search optimizes the routes it evaluates. Its geometric screen and the supplied station coverage limit which alternatives it can discover.
- A cold request uses one to three provider calls, including any geocoding. Two uncached remote locations leave room for one directions call. The [hosted openrouteservice API](https://giscience.github.io/openrouteservice/hosted-api-restrictions) caps its built-in alternative-route calculation at 100 km. The planner requests individual road routes so it can compare long US trips. Cached routes and geocodes last an hour. Identical simultaneous provider lookups in the same process share one request. An identical successful plan reuses its response and map link for up to 30 minutes, with zero provider calls. The browser loads map tiles separately.
- The import stores station identity and decimal pricing in the configured database. Identical locations sharing an OPIS ID are combined using their lowest listed retail price, and IDs with contradictory locations are reported for review. The CSV is a supplied price snapshot.
- A bounding-box query and a spatial tree find candidate stations. The final plan uses the half-mile corridor along each returned road route. The wider search selects a possible waypoint for the optional detour request. Station locations are projected onto route segments and converted to cumulative route miles.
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
