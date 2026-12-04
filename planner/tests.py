from decimal import Decimal as D
from gzip import decompress
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from . import routing

from .geometry import METRES_PER_MILE
from .models import Station
from .optimizer import Candidate, NoFuelPlan, optimize
from .planning import extend_detour


class FuelPlanTests(TestCase):
    def test_adds_a_cheaper_third_waypoint_when_the_pair_can_reach_it(self):
        first = Candidate(D(175), D(4), SimpleNamespace(opis_id=1), 1.0)
        second = Candidate(D(640), D(3), SimpleNamespace(opis_id=2), 1.0)
        third = Candidate(D(930), D(2), SimpleNamespace(opis_id=3), 1.0)
        plan = SimpleNamespace(distance=D(1100), stations=[])
        pair = (first, second)
        self.assertEqual(extend_detour(plan, pair, [first, second, third], D(20)), (*pair, third))

    def test_buys_minimum_at_expensive_stop_and_more_at_cheap_stop(self):
        stops = [Candidate(D(400), D("5"), "first"), Candidate(D(580), D("3"), "second")]
        purchases, total, remaining = optimize(D(1000), stops, D(50))
        self.assertEqual([(site.station, gallons) for site, gallons, _ in purchases], [
            ("first", D(8)), ("second", D(42)),
        ])
        self.assertEqual(total, D("166.00"))
        self.assertEqual(remaining, 0)

    def test_over_range_gap_fails(self):
        with self.assertRaisesRegex(NoFuelPlan, r"500\.000.*500\.001"):
            optimize(D(900), [Candidate(D("500.001"), D(2), "out of reach")], D(50))

    def test_exactly_500_miles_needs_no_purchase(self):
        self.assertEqual(optimize(D(500), [], D(50)), ([], D("0.00"), D(0)))

    def test_skips_unneeded_expensive_stop_and_uses_cheapest_duplicate(self):
        stops = [Candidate(D(100), D(8), "expensive"), Candidate(D(400), D(5), "duplicate"),
                 Candidate(D(400), D(3), "preferred")]
        purchases, total, _ = optimize(D(700), stops, D(50))
        self.assertEqual([(site.station, gallons) for site, gallons, _ in purchases], [
            ("preferred", D(20)),
        ])
        self.assertEqual(total, D("60.00"))


class TripAPITests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @staticmethod
    def provider_response(method, url, **kwargs):
        response = Mock()
        response.is_redirect = False
        if url.endswith(routing.GEOCODE_PATH):
            point = [-100, 35] if kwargs["params"]["text"] == "100 Example St, Dallas, TX" else [-90, 35]
            response.json.return_value = {
                "features": [{"properties": {"country_a": "USA"}, "geometry": {"coordinates": point}}],
            }
        else:
            waypoint_route = len(kwargs["json"]["coordinates"]) == 3
            alternative = kwargs["json"]["preference"] == "shortest" or waypoint_route
            midpoint = kwargs["json"]["coordinates"][1] if waypoint_route else [-95, 35.1 if alternative else 35]
            coords = [[-100, 35], midpoint, [-90, 35]]
            response.json.return_value = {"features": [{
                "geometry": {"coordinates": coords},
                "properties": {"summary": {"distance": 700 * METRES_PER_MILE,
                                            "duration": 30500 if alternative else 30000}},
            }]}
        return response

    @staticmethod
    def add_stations():
        fixture = {"name": "Example", "address": "Example address", "city": "Example City",
                   "state": "OK", "rack_id": "1", "coordinate_source": "unit test"}
        Station.objects.create(opis_id=1, **fixture, price=D(3), longitude=-95, latitude=35)
        Station.objects.create(opis_id=2, **fixture, price=D(1), longitude=-95, latitude=35.1)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_cheaper_route_wins_with_two_calls_and_cached_map(self, outbound):
        outbound.side_effect = self.provider_response
        self.add_stations()
        payload = {"origin": "Dallas, TX", "destination": "Tulsa, OK", "starting_fuel_gallons": 50}
        response = self.client.post("/api/v1/trips/plan/?details=1", payload, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["route"]["type"], "LineString")
        self.assertEqual(data["total_spent_usd"], "20.00")
        self.assertEqual([stop["station_id"] for stop in data["fuel_stops"]], [2])
        self.assertEqual(data["route_comparison"]["selected_preference"], "shortest")
        self.assertEqual([option["total_spent_usd"] for option in data["route_comparison"]["options"]],
                         ["60.00", "20.00"])
        self.assertEqual(data["provider_calls"], {"geocoding": 0, "routing": 2, "total": 2})
        self.assertEqual(outbound.call_count, 2)
        map_response = self.client.get(data["map_url"])
        self.assertContains(map_response, 'id="saved-plan"')
        self.assertContains(map_response, '20.00')
        compressed = self.client.get(data["map_url"], headers={"Accept-Encoding": "gzip"})
        self.assertEqual(compressed.headers["Content-Encoding"], "gzip")
        self.assertEqual(decompress(compressed.content), map_response.content)
        repeat = self.client.post("/api/v1/trips/plan/?details=1", payload, content_type="application/json").json()
        self.assertEqual(repeat["provider_calls"]["total"], 0)
        self.assertEqual(repeat["map_url"], data["map_url"])
        compact = self.client.post("/api/v1/trips/plan/", payload, content_type="application/json").json()
        self.assertEqual(set(compact), {"map_url", "fuel_stops", "total_spent_usd", "provider_calls"})
        self.assertEqual(compact["provider_calls"], {"geocoding": 0, "routing": 0, "total": 0})
        self.assertEqual(compact["map_url"], data["map_url"])
        self.assertEqual(compact["total_spent_usd"], "20.00")
        self.assertEqual(compact["fuel_stops"][0]["gallons_to_buy"], 20)

        self.assertEqual(outbound.call_count, 2)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_prices_a_road_route_through_promising_off_route_station(self, outbound):
        outbound.side_effect = self.provider_response
        self.add_stations()
        Station.objects.filter(opis_id=2).update(latitude=35.20)
        response = self.client.post("/api/v1/trips/plan/?details=1", {
            "origin": "Dallas, TX", "destination": "Tulsa, OK", "starting_fuel_gallons": 50,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["route_comparison"]["selected_preference"], "fuel_waypoint")
        self.assertEqual([stop["station_id"] for stop in data["fuel_stops"]], [2])
        self.assertEqual(outbound.call_args.kwargs["json"]["coordinates"][1], (-95.0, 35.20))
        self.assertEqual(data["provider_calls"]["total"], 3)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_uses_spare_call_for_a_feasible_detour_from_shorter_route(self, outbound):
        def provider_response(method, url, **kwargs):
            response = self.provider_response(method, url, **kwargs)
            payload = kwargs["json"]
            if payload["preference"] == "shortest":
                feature = response.json.return_value["features"][0]
                waypoints = payload["coordinates"]
                if len(waypoints) == 3:
                    feature["geometry"]["coordinates"] = [[-100, 35], waypoints[1], [-93, 35.04], [-90, 35]]
                    distance = 680
                else:
                    feature["geometry"]["coordinates"] = [[-100, 35], [-95, 35.04], [-90, 35]]
                    distance = 650
                feature["properties"]["summary"]["distance"] = distance * METRES_PER_MILE
            return response

        outbound.side_effect = provider_response
        self.add_stations()
        Station.objects.filter(opis_id=2).delete()
        response = self.client.post("/api/v1/trips/plan/?details=1", {
            "origin": "Dallas, TX", "destination": "Tulsa, OK", "starting_fuel_gallons": 50,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        fastest, shortest, detour = data["route_comparison"]["options"]
        self.assertEqual((fastest["distance_miles"], shortest["distance_miles"], detour["distance_miles"]),
                         (700.0, 650.0, 680.0))
        self.assertFalse(shortest["fuel_feasible"])
        self.assertIn("Available fuel reaches mile 500.0", shortest["error"])
        self.assertTrue(detour["fuel_feasible"])
        self.assertEqual(data["route_comparison"]["selected_preference"], "fuel_waypoint")
        self.assertEqual(data["total_spent_usd"], "54.00")
        self.assertEqual(data["provider_calls"]["total"], 3)
        self.assertEqual(outbound.call_count, 3)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_state_name_leaves_room_for_a_fuel_cost_comparison(self, outbound):
        outbound.side_effect = self.provider_response
        self.add_stations()
        result = self.client.post("/api/v1/trips/plan/?details=1", {
            "origin": "New Mexico", "destination": "Denver", "starting_fuel_gallons": 50,
        }, content_type="application/json").json()
        self.assertEqual(result["provider_calls"], {"geocoding": 1, "routing": 2, "total": 3})
        self.assertEqual(result["route_comparison"]["selected_preference"], "shortest")
        self.assertEqual(result["total_spent_usd"], "20.00")

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_long_trip_overlaps_two_directions_requests(self, outbound):
        both_started = Barrier(2, timeout=3)

        def provider_response(method, url, **kwargs):
            both_started.wait()
            return self.provider_response(method, url, **kwargs)

        self.add_stations()
        outbound.side_effect = provider_response
        response = self.client.post("/api/v1/trips/plan/?details=1", {
            "origin": "Dallas, TX", "destination": "Los Angeles, CA", "starting_fuel_gallons": 50,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_spent_usd"], "20.00")
        self.assertEqual(response.json()["provider_calls"]["total"], 2)
        self.assertEqual(outbound.call_count, 2)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_preview_reads_initial_geometry_without_provider_calls(self, outbound):
        trip = {"origin": "Dallas, TX", "destination": "Tulsa, OK", "starting_fuel_gallons": 50}
        attempt = {"X-Route-Request-ID": "12345678-1234-1234-1234-123456789abc"}
        preview_headers = {**attempt, "X-Route-Cache-Only": "preview"}
        waiting = self.client.post("/api/v1/trips/plan/?details=1", trip, content_type="application/json",
                                   headers=preview_headers)
        self.assertEqual(waiting.status_code, 204)
        self.assertEqual(waiting.content, b"")
        outbound.assert_not_called()

        def provider_response(method, url, **kwargs):
            if kwargs["json"]["preference"] == "shortest":
                preview = self.client.post("/api/v1/trips/plan/?details=1", trip, content_type="application/json",
                                           headers=preview_headers)
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.json()["type"], "LineString")
                self.assertEqual(preview.json()["coordinates"][1], [-95, 35])
            return self.provider_response(method, url, **kwargs)

        self.add_stations()
        outbound.side_effect = provider_response
        response = self.client.post("/api/v1/trips/plan/?details=1", trip, content_type="application/json", headers=attempt)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_spent_usd"], "20.00")
        self.assertEqual(outbound.call_count, 2)

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_bridges_two_fuel_gaps_with_one_waypoint_request(self, outbound):
        def provider_response(method, url, **kwargs):
            response = self.provider_response(method, url, **kwargs)
            waypoints = kwargs["json"]["coordinates"][1:-1]
            feature = response.json.return_value["features"][0]
            feature["geometry"]["coordinates"] = [[-100, 35], *waypoints, [-90, 35]]
            feature["properties"]["summary"]["distance"] = (1070 if waypoints else 1060) * METRES_PER_MILE
            return response

        outbound.side_effect = provider_response
        self.add_stations()
        Station.objects.filter(opis_id=1).update(longitude=-98.8, latitude=35.03)
        Station.objects.filter(opis_id=2).update(longitude=-94.47, latitude=35.03)

        response = self.client.post("/api/v1/trips/plan/?details=1", {
            "origin": "Dallas, TX", "destination": "Tulsa, OK", "starting_fuel_gallons": 20,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["route_comparison"]["selected_preference"], "fuel_waypoint")
        self.assertFalse(result["route_comparison"]["options"][0]["fuel_feasible"])
        self.assertEqual([stop["station_id"] for stop in result["fuel_stops"]], [1, 2])
        self.assertEqual(result["distance_miles"], 1070)
        self.assertEqual(result["provider_calls"]["total"], 3)
        self.assertEqual(outbound.call_count, 3)
        payload = outbound.call_args.kwargs["json"]
        self.assertEqual(payload["coordinates"][1:-1], [(-98.8, 35.03), (-94.47, 35.03)])
        self.assertEqual(payload["radiuses"], [3500, 350, 350, 3500])

    @override_settings(ROUTING_API_KEY="test")
    @patch("planner.routing.requests.Session.request")
    def test_budget_limited_plan_is_upgraded_on_repeat(self, outbound):
        outbound.side_effect = self.provider_response
        self.add_stations()
        payload = {"origin": "100 Example St, Dallas, TX", "destination": "100 Example St, Tulsa, OK", "starting_fuel_gallons": 50}
        attempt = {"X-Route-Request-ID": "12345678-1234-1234-1234-123456789abc"}
        first = self.client.post("/api/v1/trips/plan/", payload, content_type="application/json", headers=attempt)
        self.assertEqual(first.status_code, 200, first.content)
        data = first.json()
        self.assertEqual(data["provider_calls"], {"geocoding": 2, "routing": 1, "total": 3})
        self.assertEqual(data["route_comparison"]["status"], "provider_budget")
        self.assertEqual(data["route_comparison"]["selected_preference"], "fastest")
        self.assertEqual(data["total_spent_usd"], "60.00")
        repeat_payload = {**payload, "starting_fuel_gallons": "50.0"}
        recover = {**attempt, "X-Route-Cache-Only": "1"}
        missing = self.client.post("/api/v1/trips/plan/?details=1", repeat_payload, content_type="application/json",
                                   headers={**recover, "X-Route-Request-ID": "12345678-1234-1234-1234-123456789abd"})
        self.assertEqual(missing.status_code, 404)
        recovered = self.client.post("/api/v1/trips/plan/", repeat_payload,
                                     content_type="application/json", headers=recover).json()
        self.assertEqual(recovered["map_url"], data["map_url"])
        self.assertEqual(recovered["route"]["type"], "LineString")
        self.assertEqual(recovered["provider_calls"]["total"], 0)
        self.assertEqual(outbound.call_count, 3)
        repeat = self.client.post("/api/v1/trips/plan/?details=1", repeat_payload, content_type="application/json").json()
        self.assertEqual(repeat["route_comparison"]["status"], "compared")
        self.assertEqual(repeat["total_spent_usd"], "20.00")
        self.assertEqual(repeat["provider_calls"], {"geocoding": 0, "routing": 1, "total": 1})
        self.assertNotEqual(repeat["map_url"], data["map_url"])
        self.assertContains(self.client.get(data["map_url"]), '"status": "provider_budget"')
        cached = self.client.post("/api/v1/trips/plan/?details=1", repeat_payload, content_type="application/json").json()
        self.assertEqual(cached["map_url"], repeat["map_url"])
        self.assertEqual(cached["provider_calls"]["total"], 0)
        self.assertEqual(outbound.call_count, 4)

    def test_invalid_starting_fuel_rejected_before_provider_call(self):
        trip = {"origin": "Dallas, TX", "destination": "Tulsa, OK"}
        for fuel in ({}, {"starting_fuel_gallons": ""}, {"starting_fuel_gallons": "NaN"},
                     {"starting_fuel_gallons": -1}, {"starting_fuel_gallons": 51}):
            with self.subTest(fuel=fuel):
                response = self.client.post("/api/v1/trips/plan/?details=1", trip | fuel,
                                            content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("starting fuel", response.json()["error"].lower())
