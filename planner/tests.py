from decimal import Decimal as D
from unittest.mock import patch

from django.test import TestCase

from .geometry import METRES_PER_MILE
from .models import Station
from .optimizer import Candidate, NoFuelPlan, optimize


class FuelPlanTests(TestCase):
    def test_buys_minimum_at_expensive_stop_and_more_at_cheap_stop(self):
        stops = [Candidate(D(400), D("5"), "first"), Candidate(D(580), D("3"), "second")]
        purchases, total, remaining = optimize(D(1000), stops, D(50))
        self.assertEqual([(site.station, gallons) for site, gallons, _ in purchases], [
            ("first", D(8)), ("second", D(42)),
        ])
        self.assertEqual(total, D("166.00"))
        self.assertEqual(remaining, 0)

    def test_over_range_gap_fails(self):
        with self.assertRaises(NoFuelPlan):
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
    @patch("planner.routing.directions")
    @patch("planner.routing.geocode")
    def test_returns_geometry_and_purchased_fuel_from_database(self, geocode, directions):
        geocode.side_effect = {"Example, TX": [-100, 35], "Example, AR": [-90, 35]}.__getitem__
        directions.return_value = ([[-100, 35], [-95, 35], [-90, 35]], 700 * METRES_PER_MILE)
        fixture = {"name": "Example", "address": "Example address", "city": "Example City",
                   "state": "OK", "rack_id": "1", "coordinate_source": "unit test"}
        Station.objects.create(opis_id=1, **fixture, price=D(3), longitude=-95, latitude=35)
        Station.objects.create(opis_id=2, **fixture, price=D(1), longitude=-95, latitude=35.1)
        response = self.client.post(
            "/api/v1/trips/plan/", {"origin": "Example, TX", "destination": "Example, AR"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["route"]["type"], "LineString")
        self.assertEqual(data["total_spent_usd"], "60.00")
        self.assertEqual([stop["station_id"] for stop in data["fuel_stops"]], [1])
        self.assertEqual(geocode.call_count, 2)
        directions.assert_called_once()
        map_response = self.client.get(data["map_url"])
        self.assertContains(map_response, 'id="saved-plan"')
        self.assertContains(map_response, '60.00')
        directions.assert_called_once()

    def test_invalid_starting_fuel_rejected_before_provider_call(self):
        response = self.client.post(
            "/api/v1/trips/plan/", {"origin": "Dallas, TX", "destination": "Tulsa, OK",
                                  "starting_fuel_gallons": "NaN"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
