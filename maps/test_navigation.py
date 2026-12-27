from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import Place, Service


_ORIGIN = {"latitude": 14.5835, "longitude": 120.9799}
_DESTINATION = {"latitude": 14.535, "longitude": 120.982}
_WAYPOINTS = {
    "origin": _ORIGIN,
    "destination": _DESTINATION,
}
_LINE = [[120.9799, 14.5835], [120.982, 14.535]]
_ROUTE = {
    "geometry": {"type": "MultiLineString", "coordinates": [_LINE]},
    "properties": {
        "distance": 502_000,
        "time": 4000,
        "toll": True,
        "ferry": False,
        "legs": [{
            "steps": [{
                "distance": 502_000,
                "time": 4000,
                "from_index": 0,
                "to_index": 1,
                "instruction": {"text": "Turn right.", "type": "Right"},
            }],
        }],
    },
}


def _route_response(route):
    return Mock(status_code=200, headers={}, **{"json.return_value": {"features": [route]}})


@override_settings(ROOT_URLCONF="maps.urls")
class MapsNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.service = Service.objects.get(name="Geoapify")
        cls.service.key = "test-provider-key"
        cls.service.save(update_fields=["key"])

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=SimpleNamespace(is_authenticated=True))
        self.get = self.enterContext(patch("maps.services.geoapify.service.requests.get"))
        self.redis = self.enterContext(patch("maps.services.geoapify.quota.get_redis_connection")).return_value
        self.redis.eval.return_value = 0

    def set_response(self, data, status=200, headers=None):
        self.get.return_value = Mock(status_code=status, headers=headers or {})
        self.get.return_value.json.return_value = data

    def test_search_returns_only_public_fields(self):
        self.set_response({"results": [{
            "name": "Mall",
            "formatted": "Mall, Pasay",
            "lat": 14.535,
            "lon": 120.982,
            "place_id": "provider-only-id",
            "result_type": "amenity",
        }], "query": {"apiKey": "test-provider-key"}})

        response = self.client.get("/places", {"q": " Mall ", "limit": 3})

        self.assertEqual(response.status_code, 200)
        result, = response.json()["places"]
        self.assertTrue(result.pop("place_token"))
        self.assertEqual(result, {"name": "Mall", "address": "Mall, Pasay", "type": "amenity", **_DESTINATION})
        self.assertFalse(Place.objects.exists())
        self.assertEqual(self.get.call_args.kwargs["params"]["text"], "Mall")
        self.assertEqual(self.get.call_args.kwargs["params"]["limit"], 3)
        self.assertNotIn("test-provider-key", response.content.decode())
        self.redis.eval.assert_called_once()

    def test_search_prioritizes_saved_places_and_merges_provider_duplicates(self):
        place = Place.objects.create(provider="geoapify", external_id="known", name="Mall Annex", address="Pasay", **_DESTINATION)
        self.set_response({"results": [
            {"name": "Other mall", "formatted": "Other mall, Pasay", "lat": 14.535, "lon": 120.982},
            {"name": "Old mall name", "formatted": "Old address", "lat": 14.54, "lon": 120.99, "place_id": "known"},
            {"name": "Old mall name", "formatted": "Old address", "lat": 14.54, "lon": 120.99, "place_id": "known"},
        ]})
        saved, other = self.client.get("/places", {"q": "Mall"}).json()["places"]
        self.assertEqual((saved["place_id"], saved["name"], saved["latitude"]), (str(place.pk), place.name, place.latitude))
        self.assertNotIn("place_token", saved)
        self.assertNotIn("place_token", other)
        self.assertEqual(other["name"], "Other mall")
        self.assertEqual(other["type"], "unknown")

    def test_search_can_return_no_places(self):
        self.set_response({"results": []})
        response = self.client.get("/places/", {"q": "Unknown place"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["places"], [])

    def test_another_provider_does_not_replace_geoapify(self):
        self.service.delete()
        Service.objects.create(name="Other provider", key="other-provider-key", is_default=True)

        response = self.client.get("/places", {"q": "Mall"})

        self.assertEqual(response.status_code, 503)
        self.get.assert_not_called()

    def test_geoapify_record_can_disable_requests(self):
        self.service.is_active = False
        self.service.save(update_fields=["is_active"])

        response = self.client.get("/places", {"q": "Mall"})

        self.assertEqual(response.status_code, 503)
        self.get.assert_not_called()

    def test_empty_key_blocks_requests_until_configured(self):
        self.service.key = ""
        self.service.save(update_fields=["key"])

        response = self.client.post("/directions", _WAYPOINTS, format="json")

        self.assertEqual(response.status_code, 503)
        self.get.assert_not_called()

        self.service.key = "updated-provider-key"
        self.service.save(update_fields=["key"])
        self.set_response({"features": [_ROUTE]})
        response = self.client.post("/directions", {**_WAYPOINTS, "purpose": "reroute"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.get.call_args.kwargs["params"]["apiKey"], "updated-provider-key")

    def test_only_one_default_service_is_allowed(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Service.objects.create(name="Other provider", key="other-provider-key", is_default=True)

    def test_reroute_normalizes_one_route_and_charges_for_one_request(self):
        self.set_response({"features": [_ROUTE]})

        response = self.client.post("/directions", {**_WAYPOINTS, "purpose": "reroute"}, format="json")

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["geometry"], {"type": "LineString", "coordinates": _LINE})
        self.assertEqual(result["distance_meters"], 502_000)
        self.assertEqual(result["duration_seconds"], 4000)
        self.assertEqual(result["steps"][0]["maneuver"], "turn_right")
        self.assertEqual(result["alternatives"], [])
        self.assertTrue(result["has_tolls"])
        self.assertEqual(
            self.get.call_args.kwargs["params"]["waypoints"], "14.5835,120.9799|14.535,120.982",
        )
        self.assertEqual(self.get.call_args.kwargs["params"]["type"], "balanced")
        self.assertEqual(self.get.call_args.kwargs["params"]["mode"], "drive")
        self.assertEqual(self.get.call_args.kwargs["params"]["avoid"], "ferries:1")
        self.get.assert_called_once()
        self.redis.eval.assert_called_once()
        self.assertEqual(self.redis.eval.call_args.args[-1], 2)
        self.redis.incrby.assert_called_once_with(self.redis.eval.call_args.args[2], 1)

    def test_driving_uses_ferry_only_after_no_road_route(self):
        ferry = deepcopy(_ROUTE)
        ferry["properties"]["legs"][0]["steps"][0]["instruction"]["type"] = "FerryEnter"
        self.get.side_effect = [
            Mock(status_code=400, **{"json.return_value": {"message": "No path could be found for input."}}),
            _route_response(ferry),
        ]

        response = self.client.post(
            "/directions", {**_WAYPOINTS, "purpose": "reroute", "avoid": ["tolls"]}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["uses_ferry"])
        self.assertEqual(response.json()["alternatives"], [])
        self.assertEqual(
            [call.kwargs["params"].get("avoid") for call in self.get.call_args_list],
            ["tolls|ferries:1", "tolls"],
        )

    def test_explicit_ferry_avoidance_never_falls_back(self):
        self.set_response({"message": "No path could be found for input."}, status=400)
        response = self.client.post(
            "/directions", {**_WAYPOINTS, "purpose": "reroute", "avoid": ["ferries"]}, format="json",
        )
        self.assertEqual(response.json()["code"], "no_route")
        self.get.assert_called_once()

    def test_driving_does_not_fall_back_on_rate_limit(self):
        self.set_response({}, status=429)
        response = self.client.post("/directions", _WAYPOINTS, format="json")
        self.assertEqual(response.status_code, 429)
        self.get.assert_called_once()

    def test_preview_returns_distinct_options_with_measured_reasons(self):
        short = deepcopy(_ROUTE)
        short["properties"]["distance"] -= 3000
        short["geometry"]["coordinates"][0].insert(1, [120.98, 14.56])
        fewer_turns = deepcopy(_ROUTE)
        fewer_turns["properties"]["legs"][0]["steps"][0]["instruction"]["type"] = "Straight"
        fewer_turns["geometry"]["coordinates"][0].insert(1, [120.984, 14.55])
        self.get.side_effect = [_route_response(route) for route in (_ROUTE, short, fewer_turns)]

        response = self.client.post(
            "/directions", {**_WAYPOINTS, "avoid": ["tolls", "ferries", "highways"]}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["geometry"]["coordinates"], _LINE)
        self.assertEqual(result["label"], "Recommended")
        self.assertEqual(result["turn_count"], 1)
        self.assertEqual(
            [(route["label"], route["reason"]) for route in result["alternatives"]],
            [
                ("Shorter distance", "3,000 m shorter than the recommended route."),
                ("Fewer turns", "1 fewer turn than the recommended route."),
            ],
        )
        self.assertEqual(result["alternatives"][1]["turn_count"], 0)
        self.assertEqual(
            [call.kwargs["params"]["type"] for call in self.get.call_args_list],
            ["balanced", "short", "less_maneuvers"],
        )
        self.assertEqual(
            [call.kwargs["params"]["avoid"] for call in self.get.call_args_list],
            ["tolls|ferries|highways"] * 3,
        )
        self.assertEqual([call.args[-1] for call in self.redis.eval.call_args_list], [4, 4, 4])

    def test_walking_preview_uses_only_walking_and_supported_preferences(self):
        self.set_response({"features": [_ROUTE]})
        response = self.client.post(
            "/directions", {**_WAYPOINTS, "mode": "walk", "avoid": ["ferries", "ferries"]}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [
                (params["mode"], params["type"], params["avoid"])
                for params in (call.kwargs["params"] for call in self.get.call_args_list)
            ],
            [("walk", "balanced", "ferries"), ("walk", "short", "ferries")],
        )
        self.assertEqual([call.args[-1] for call in self.redis.eval.call_args_list], [2, 2])

    def test_transit_preview_and_cycling_reroute_each_make_one_call(self):
        self.set_response({"features": [_ROUTE]})
        for mode, purpose in (("transit", "preview"), ("bicycle", "reroute")):
            with self.subTest(mode=mode):
                self.get.reset_mock()
                response = self.client.post(
                    "/directions", {**_WAYPOINTS, "mode": mode, "purpose": purpose}, format="json",
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["alternatives"], [])
                self.get.assert_called_once()
                self.assertEqual(self.get.call_args.kwargs["params"]["mode"], mode)
                self.assertEqual(self.get.call_args.kwargs["params"]["type"], "balanced")

    def test_preview_omits_duplicate_routes(self):
        self.set_response({"features": [_ROUTE]})

        response = self.client.post("/directions", {**_WAYPOINTS, "purpose": "preview"}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["alternatives"], [])
        self.assertEqual(self.get.call_count, 3)

    def test_preview_returns_primary_when_quota_blocks_alternatives(self):
        self.set_response({"features": [_ROUTE]})
        self.redis.eval.side_effect = [0, 1]

        response = self.client.post("/directions", _WAYPOINTS, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["alternatives"], [])
        self.get.assert_called_once()
        self.assertEqual(self.redis.eval.call_count, 2)

    def test_validation_never_calls_provider(self):
        self.assertEqual(self.client.get("/places", {"q": " "}).status_code, 400)
        self.assertEqual(self.client.get("/places", {"q": "Mall", "limit": 11}).status_code, 400)
        for value in (91, "NaN"):
            request = {**_WAYPOINTS, "origin": {**_ORIGIN, "latitude": value}}
            self.assertEqual(self.client.post("/directions", request, format="json").status_code, 400)
        self.assertEqual(
            self.client.post("/directions", {**_WAYPOINTS, "purpose": "unknown"}, format="json").status_code,
            400,
        )
        for options in (
            {"mode": "casual"},
            {"mode": ["walk", "drive"]},
            {"avoid": ["unknown"]},
            {"mode": "walk", "avoid": ["tolls", "highways"]},
        ):
            with self.subTest(options=options):
                response = self.client.post("/directions", {**_WAYPOINTS, **options}, format="json")
                self.assertEqual(response.status_code, 400)
        self.get.assert_not_called()
        self.redis.eval.assert_not_called()

    def test_anonymous_requests_never_call_provider(self):
        response = APIClient().get("/places", {"q": "Mall"})
        self.assertIn(response.status_code, (401, 403))
        self.get.assert_not_called()

    def test_unreachable_route_returns_a_stable_error(self):
        self.set_response({"message": "No path could be found for input. provider-only-data"}, status=400)
        response = self.client.post("/directions/", _WAYPOINTS, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "no_route")
        self.assertNotIn("provider-only-data", response.content.decode())

    def test_quota_blocks_upstream_requests(self):
        self.redis.eval.return_value = 17
        response = self.client.get("/places", {"q": "Mall"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "17")
        self.assertEqual(self.redis.eval.call_args.args[4:6], (2400, 4))
        self.get.assert_not_called()

    def test_upstream_timeout_and_rate_limit_are_sanitized(self):
        self.get.side_effect = requests.Timeout("private URL with test-provider-key")
        response = self.client.get("/places", {"q": "Mall"})
        self.assertEqual(response.status_code, 504)
        self.assertNotIn("test-provider-key", response.content.decode())

        self.get.side_effect = None
        self.set_response({"private": "test-provider-key"}, status=429, headers={"Retry-After": "12"})
        response = self.client.get("/places", {"q": "Mall"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "12")
