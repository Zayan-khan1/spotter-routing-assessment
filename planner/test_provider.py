from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from requests import Response

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from . import routing
from .places import find_place


class PlaceLookupTests(SimpleTestCase):
    def test_full_state_and_unique_city_use_the_bundled_index(self):
        expected = find_place("Albuquerque, NM")
        self.assertIsNotNone(expected)
        self.assertEqual(find_place("Albuquerque New Mexico"), expected)
        self.assertEqual(find_place("Albuquerque"), expected)
        self.assertEqual(find_place("Denver, Colorado"), find_place("Denver, CO"))
        self.assertIsNone(find_place("Denver"))  # Multiple states have a Denver.
        self.assertIsNone(find_place("123 Main St, Albuquerque, NM"))
        self.assertEqual(find_place("San Francisco, CA"), (-122.419, 37.7793))


@override_settings(ROUTING_API_KEY="test")
class SharedRequestTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    @patch("planner.routing.requests.Session.request")
    def test_redirects_do_not_add_provider_requests(self, outbound):
        redirect = Response()
        redirect.status_code = 307
        redirect.headers["Location"] = "/another-endpoint"
        outbound.return_value = redirect
        calls = routing.ProviderCalls()

        for index in range(3):
            with self.assertRaisesRegex(routing.RouteProviderError, "redirected"):
                routing._request(routing.GEOCODE_PATH, {"text": f"example-{index}"}, calls)
        with self.assertRaisesRegex(routing.RouteProviderError, "budget"):
            routing._request(routing.GEOCODE_PATH, {"text": "fourth-lookup"}, calls)

        self.assertEqual(outbound.call_count, 3)
        self.assertEqual(calls.snapshot()["total"], 3)
        self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in outbound.call_args_list))

    def test_inflight_requests_share_success_and_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                started, joined = Event(), Event()
                key = {"text": f"test-{fail}"}
                counters = [routing.ProviderCalls(), routing.ProviderCalls()]

                class ObservedFuture(Future):
                    def result(self, timeout=None):
                        joined.set()
                        return super().result(timeout)

                def fetch(*args):
                    started.set()
                    self.assertTrue(joined.wait(5), "Second request did not join the first")
                    if fail:
                        raise routing.RouteProviderError("upstream error")
                    return {"features": []}

                with (
                    patch.object(routing, "Future", ObservedFuture),
                    patch.object(routing, "_fetch", side_effect=fetch) as outbound,
                    ThreadPoolExecutor(max_workers=2) as pool,
                ):
                    owner = pool.submit(routing._request, routing.GEOCODE_PATH, key, counters[0])
                    self.assertTrue(started.wait(5))
                    waiter = pool.submit(routing._request, routing.GEOCODE_PATH, key, counters[1])
                    for result in (owner, waiter):
                        if fail:
                            with self.assertRaisesRegex(routing.RouteProviderError, "upstream error"):
                                result.result(timeout=5)
                        else:
                            self.assertEqual(result.result(timeout=5), {"features": []})
                    outbound.assert_called_once()
                    self.assertEqual([calls.snapshot()["total"] for calls in counters], [1, 0])

                with patch.object(routing, "_fetch", return_value={"features": []}) as retry:
                    routing._request(routing.GEOCODE_PATH, key, routing.ProviderCalls())
                    self.assertEqual(retry.call_count, int(fail))
