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

The default response returns `map_url`, the recommended `fuel_stops` with prices and purchase quantities, `total_spent_usd`, and `provider_calls` for the current request. Open the map link to see the selected route and stops. For the GeoJSON line, estimated driving time, fuel remaining, and route comparison, use `/api/v1/trips/plan/?details=1`. Both formats use the same planning cache. Map links expire after 30 minutes. Invalid input returns 400, an unresolved address or infeasible fuel plan returns 422, and an unavailable provider returns 502.

## Design Decisions & Assumptions

### Starting fuel, range, and cost

- **The truck's starting fuel is a required input.** The brief specifies a 500-mile maximum range and 10 MPG, which implies a 50-gallon tank. It leaves the starting level unspecified, so the form starts blank and the API requires `starting_fuel_gallons` between 0 and 50, including decimals. For example, 20 gallons gives the truck 200 miles to reach its first fuel stop or destination.
- **The range applies to the fuel available on each leg.** A trip can span more than 500 miles and include several stops. The planner assumes a constant 10 MPG and allows arrival with an empty tank. It takes fuel left from previous legs into account at every stop.
- **The total is the estimated amount paid during the trip.** `total_spent_usd` sums the gallons bought at each stop multiplied by that station's listed retail price. Starting fuel is inventory already in the tank. A trip can use that fuel and show a purchase cost of $0.

### Choosing a cost-effective route

- **Fuel purchase cost comes first.** The planner evaluates the fastest route first. If that route needs no purchases, $0 is the minimum possible purchase cost, so the search can finish. Otherwise it checks a distance-focused route if the call budget allows and may use one more request to verify a detour through one or two priced stations. It picks the lowest-cost feasible plan among the routes evaluated. Driving time breaks ties among those options. The planner sets no cap on total driving time or trip mileage.
- **Fuel stops and routes are optimized at different levels.** On each road route, the planner projects nearby stations onto the route and calculates the lowest purchase cost for those fixed station positions. It buys enough to reach a cheaper station within range, or buys up to a full tank, capped by what is needed to reach the destination. A monotonic stack finds the next cheaper station in linear time after sorting. Across routes, the planner compares a limited set of road options, so a cheaper road or station combination may exist outside the search.
- **The planner screens one- and two-station detours locally.** It estimates added mileage using straight-line distances and tests whether the resulting fuel stops are reachable with the available fuel. It evaluates individual stations and checks pairs drawn from up to 12 of the cheapest candidates and 12 of the closest to each base route. The pair shortlist bounds local computation and can miss other combinations.
- **A promising pair can be extended with a third stop.** The planner checks whether adding a station to the best pair may lower the fuel bill when the truck rejoins the base route farther ahead. It estimates the approach with two straight segments over an eight-mile stretch on either side of each stop. This distance is a screening model parameter. The provider supplies the actual detour mileage.
- **One directions call verifies the selected detour.** The candidate stations go into the same request in route order. The planner recalculates reachability, purchase quantities, and total cost using the returned road geometry and mileage. A detour that consumes more fuel than its price savings justify loses to the cheaper feasible plan.
- **The route is a simplified driving model.** openrouteservice uses its driving-car profile because the brief supplies no truck dimensions or weight. Ordinary fuel stop candidates are stations within half a mile of the returned route. Their positions are projected onto the road, so driveway mileage and access restrictions can affect a real trip. Estimated drive time excludes time spent refueling.

### Using the supplied fuel data

- **The CSV supplies prices and public directories supply coordinates.** The assessment file lacks latitude and longitude, and many addresses use exits or intersections. The import joins reliable station matches by brand, store number, city, and state. It retains rows with unresolved coordinates for reference and uses mapped stations for planning. The station coordinates and directory sources are documented [below](#station-coordinate-coverage).
- **Duplicate records and missing coverage are handled explicitly.** When one OPIS ID repeats at the same location, the import keeps the lowest listed retail price. It skips IDs with conflicting location records and reports the count. Prices reflect the supplied snapshot. If the available fuel runs out before the next mapped station or the destination, the planner reports the gap. If every evaluated route is infeasible, the API returns HTTP 422.

### Location lookup and provider calls

- **Location inputs can be as specific as a street address.** The bundled Gazetteer resolves recognized city and state pairs, full state names, and unambiguous city names locally. City and state names use representative points. Street addresses and ambiguous names use openrouteservice geocoding with a US filter. `scripts/build_place_index.py` reproduces the local index. [2025 US Census Gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2025.html)
- **The app makes at most three provider calls per plan, including geocoding.** Every outbound call reserves a slot before sending. Errors count against the budget, and the HTTP client uses no automatic retries or redirects. A trip that needs no fuel purchase can finish in one directions call if both endpoints resolve locally. Two uncached remote lookups leave one call for directions. The hosted provider limits its built-in alternative-route feature to 100 km, so the planner requests individual road routes when it has budget to compare longer trips. [Hosted openrouteservice limits](https://giscience.github.io/openrouteservice/hosted-api-restrictions)
- **Long trips can overlap the two initial directions calls.** If the endpoints are farther apart than the starting fuel can cover even after allowing for both road snaps, and two calls are available, the fastest and distance-focused requests run concurrently. Other trips check the fastest route first so a trip that can finish on its starting fuel can avoid a second directions call.
- **The planner reuses completed work.** Geocodes and route geometry are cached for an hour. Simultaneous identical lookups in the same process share an upstream request. A completed trip comparison can be reused for up to 30 minutes with zero provider calls. If the call budget allows only the initial route, its map is still available. Submitting the trip again can use the cached lookups to compare alternatives. The browser loads map tiles separately.
- **Provider connections can be reused.** Sequential requests on the same worker thread share an HTTP session. Separate threads keep separate sessions for concurrent directions calls.
- **The map can show the initial route during comparison.** A slow request can display a dashed preview from geometry the server already has. The final route and price appear once the comparison finishes. The preview reads from the local cache and makes zero provider calls.
- **San Francisco uses a road-accessible representative point.** Its Census reference point is offshore and the routing provider could not snap it to a road. City-level requests use the City Hall coordinates. [San Francisco civic data example](https://github.com/city-of-san-francisco/city-of-san-francisco)

## Station coordinate coverage

The assessment CSV has no coordinates, and most addresses use interstate exits or intersections. The included `data/demo_stations.csv` contains six locations matched by Pilot/Flying J store number and city against the operator's public locator. Prices come entirely from the supplied CSV. The recommended `enrich_stations` command expands coverage by matching the supplied CSV against [All The Places](https://www.alltheplaces.xyz/). It joins four public chain directories on brand, store number, city and state, rejects ambiguous matches, and keeps the operator-verified seed records. One live run produced 1,493 matches across 44 states. The import retains unlocated records and excludes them from planning. The API reports the number of mapped candidates when no evaluated route has a feasible fuel plan.

If the public feeds are temporarily unavailable, the six verified seed rows are enough to demonstrate the Oklahoma City–Indianapolis corridor. Pass `--coordinates data/demo_stations.csv` to the import command.

To widen coverage, use a coordinate file with columns `opis_id,latitude,longitude,source`. For conventional street addresses, an optional command imports exact matches from the [US Census batch geocoder](https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html/):

```sh
python manage.py census_station_coordinates fuel-prices-for-be-assessment.csv data/census.csv --state OK
```

Merge any reviewed matches with your coordinate CSV and import the combined file. Highway exit descriptions typically require matching to a reliable station directory or map feature. City centroids are unsuitable as stop locations.

Locator references: [Ardmore](https://pilotcompany.com/locations/us/ok/ardmore/2450-cooper-dr), [Tulsa](https://pilotcompany.com/locations/us/ok/tulsa/121-n-129th-e-ave), [Joplin #317](https://pilotcompany.com/locations/us/mo/joplin/4500-hwy-43), [Joplin #669](https://pilotcompany.com/locations/us/mo/joplin/11570-hwy-ff), [Springfield](https://pilotcompany.com/locations/us/mo/springfield/4939-w-chestnut-expy), and [Effingham](https://pilotcompany.com/locations/us/il/effingham/1701-w-evergreen-ave).

## Alternatives Considered but Rejected

- **Assume a full starting tank.** This made the form shorter but could change the first reachable stop and understate purchases. The planner now requires the actual starting gallons.
- **Value the fuel already in the tank at the nearest station's price.** This estimated the value of existing fuel using a price that may differ from what the driver paid. The reported cost now measures purchases during this trip.
- **Screen only within four miles and require at least $0.50 in estimated savings.** Those thresholds could discard reachable, lower-cost options. The detour screen now uses fuel reach, available prices, and estimated added mileage.
- **Ask the provider for a road route for each detour.** An exploratory Dallas to Los Angeles run verified a $285.17 option by requesting multiple detours separately. Using that method per trip would exceed the call budget. The planner ranks candidate detours locally and requests one when the budget allows.
- **Use placeholder coordinates for stations with unverified locations.** A city center or guessed location could make a fuel stop appear reachable when it is not. Stations without reliable coordinates stay in the imported data and are excluded from fuel planning.

## Verification

`python manage.py test` covers reachability, purchase quantities, route comparison, request budgets, caching, and serving the saved map. A regression test checks that two stops can bridge fuel gaps in one detour request. The API tests use mocked provider responses and PostgreSQL station records. The tests do not need an API key.

Both Postman examples were also verified with the live routing provider on a fresh PostgreSQL database using just the six seed coordinates. The Oklahoma City to Indianapolis example returned two fuel stops in three provider calls. The Oklahoma City to Tulsa example needed one call and no fuel stops. Both returned working map links.

### Testing and iteration

Each row compares the same trip and starting fuel before and after the change. The tested starting gallons are included because they affect both reachability and cost. Bare city names and city-and-state inputs can resolve to different coordinates.

| Test case | What the first test showed | Change and retest |
| --- | --- | --- |
| Dallas, TX to Atlanta, GA with 10 gallons | The two initial road routes had no feasible fuel plan. | Broadened station screening beyond the initial four-mile search. The live retest found a feasible **$205.77** detour in three provider calls. |
| Dallas, TX to Atlanta, GA with 20 gallons | The best initial plan cost **$175.02**. | The wider detour search found a **$169.64** plan with one additional directions call, staying within three calls total. |
| Two fuel gaps in a controlled route fixture | The initial route was infeasible and either detour station alone left a gap. | Evaluated the stations as a pair. In the automated test, one directions request through both waypoints produced a feasible plan with two fuel stops and three provider calls total. |
| Dallas to Los Angeles with 50 gallons and both locations already resolved | The two-waypoint search returned **$287.42**. | Added a local check for a third station along a forward detour. The live retest verified **$286.33** using three directions calls. |
| The same Dallas to Los Angeles inputs with a cold cache | Two location lookups left room for one road route at **$291.49**. The trip cache then kept serving that initial quote. | Kept the initial map available and let a repeat compare alternatives using the cached lookups. The live retest returned **$286.33** in two calls, then returned that result again with zero calls. |

The examples above use the imported station matches except for the controlled regression fixture. The separate six-coordinate setup check confirms the repository's demo procedure with the smaller seed dataset.

A repeatable random sample of ten US city pairs used starting fuel between 20.2 and 49.9 gallons. It included no-purchase trips, longer comparisons, and a trip that was infeasible with the supplied station coverage. The sample also exposed the San Francisco endpoint issue. After correcting its reference point, Los Angeles to San Francisco with 41.2 gallons returned a 380.5-mile route in one call with $0.00 in purchases.

Cold response times depend on provider latency, route length, and how many upstream calls the plan needs. Django compresses GeoJSON responses and saved map pages for clients that accept gzip, keeping the route coordinates intact while reducing transfer size.

If the browser loses its connection while a plan is running, the page briefly checks the cache for the result. Those checks make zero routing-provider calls.

### Measured performance

The following payload sizes are from a local HTTP test of Dallas to Los Angeles with 50 gallons of starting fuel. The compressed responses decoded to the same content as the uncompressed responses.

| Response | Uncompressed | Gzip | Reduction |
| --- | ---: | ---: | ---: |
| Route plan JSON | 314,426 bytes | 91,147 bytes | 71.0% |
| Saved map HTML | 348,197 bytes | 95,181 bytes | 72.7% |

In a separate live test with city and state inputs and 50 starting gallons, overlapping the first two directions requests reduced one cold Dallas, TX to Los Angeles, CA run from **4.84 seconds to 4.19 seconds**. Both runs returned the same **$290.00** plan in three provider calls. A cached repeat made zero provider calls. The timings reflect that run and vary with provider latency.

In one Firefox run from Denver to Phoenix with 47.9 starting gallons, the initial route appeared after **6.52 seconds** and the final **$86.83** plan appeared after **11.07 seconds**. The three provider calls covered the full comparison. The map preview made its geometry available about **4.55 seconds** earlier.
