from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase, TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from entity.models import Entity
from event.map_feed import event_pins
from event.serializers import SeriesInput, absolute_range
from maps.item_views import ItemListView, ItemViewportView
from maps.models import Item, Place
from user.models import Account


class EventRangeTests(SimpleTestCase):
    def test_create_range_checks_date_and_time_together(self):
        cases = (
            ("2027-01-01T00:00", "2027-01-01T10:00", True),
            ("2027-01-01T12:00", "2027-01-01T10:00", False),
            ("2027-01-01T10:00", "2027-01-01T10:00", False),
            ("2027-01-01T22:00", "2027-01-02T00:00", True),
            ("2027-01-01T22:00", "2027-01-03T10:00", True),
            ("2027-01-01T12:00", "2026-12-31T23:00", False),
            ("2027-01-01T10:00", "2028-01-02T10:00", True),
            ("2027-01-01T10:00", "2028-01-02T10:01", False),
            ("2027-01-01T00:00", "2027-01-02", False),
        )
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                form = SeriesInput(data={"title": "Weekend ride", "starts_local": start,
                    "ends_local": end, "device_time_zone": "Asia/Manila"}, context={"actor": None})
                self.assertEqual(form.is_valid(), expected, form.errors)
                if not expected:
                    self.assertIn("ends_local", form.errors)

    def test_partial_edit_compares_with_stored_endpoint_in_event_zone(self):
        series = SimpleNamespace(access="public", repeat_frequency="none", repeat_weekdays=[],
            place=None, map_item=None, pin_latitude=None, pin_longitude=None, meeting_format=None,
            venue_label="", venue_address="", venue_instructions="",
            time_zone="Asia/Manila", starts_at=datetime(2027, 1, 1, 4, tzinfo=UTC),
            ends_at=datetime(2027, 1, 1, 6, tzinfo=UTC))
        form = SeriesInput(instance=series, data={"ends_local": "2027-01-01T10:00"}, partial=True)
        self.assertFalse(form.is_valid())
        self.assertIn("ends_local", form.errors)

    def test_occurrence_range_rejects_a_nonexistent_local_time(self):
        zone = ZoneInfo("America/New_York")
        with self.assertRaises(ValidationError) as failure:
            absolute_range(datetime(2027, 3, 14, 2, 30), datetime(2027, 3, 14, 4), zone)
        self.assertIn("starts_local", failure.exception.detail)

    def test_occurrence_range_uses_earlier_instant_during_repeated_hour(self):
        zone = ZoneInfo("America/New_York")
        start, end = absolute_range(datetime(2027, 11, 7, 1, 30), datetime(2027, 11, 7, 2), zone)
        self.assertEqual(start, datetime(2027, 11, 7, 5, 30, tzinfo=UTC))
        self.assertEqual(end - start, timedelta(minutes=90))


class EventVenuePinTests(SimpleTestCase):
    def test_joined_event_controls_shared_venue_marker_and_edge(self):
        now = datetime(2027, 1, 1, 5, tzinfo=UTC)
        venue = {"place_id": "shared-place", "latitude": 14.6, "longitude": 121.0}
        actor = object()
        realm = SimpleNamespace(latest_map_invites=[])
        events = [
            SimpleNamespace(pk="live", access="public", repeat_frequency="none", overrides=MagicMock(), realm=realm),
            SimpleNamespace(pk="joined", access="public", repeat_frequency="weekly", overrides=MagicMock(), realm=realm),
        ]
        live = SimpleNamespace(starts_at=now - timedelta(minutes=10))
        upcoming = SimpleNamespace(starts_at=now + timedelta(hours=1))
        rows = MagicMock()
        rows.filter.return_value = rows
        rows.distinct.return_value = rows
        rows.prefetch_related.return_value = events

        def details(series, _actor, occurrence, **_kwargs):
            return {"id": series.pk, "host": {"name": series.pk}, "starts_at": occurrence.starts_at,
                "status": "live" if occurrence is live else "upcoming"}

        with (patch("event.map_feed.visible_map_series", return_value=rows),
              patch("event.map_feed.map_event_access", side_effect=[(False, False), (True, False)] * 3),
              patch("event.map_feed.next_occurrence", side_effect=[live, upcoming] * 3),
              patch("event.map_feed.occurrence_venue", return_value=venue),
              patch("event.map_feed.event_data", side_effect=details),
              patch("event.map_feed.timezone.now", return_value=now)):
            viewports = [
                {"west": 120.99, "east": 121.01, "south": 14.59, "north": 14.61, "zoom": 17},
                {"west": 115, "east": 125, "south": 10, "north": 20, "zoom": 8},
                {"west": 122, "east": 123, "south": 14, "north": 15, "zoom": 12},
            ]
            for bounds in viewports:
                with self.subTest(bounds=bounds):
                    pin, = event_pins(actor, bounds, blocked=())
                    self.assertEqual(pin["id"], "shared-place")
                    self.assertEqual(pin["effective_priority"], "main")
                    self.assertEqual(pin["marker_badge"], "clock")
                    self.assertEqual(pin["host"]["name"], "joined")
                    self.assertEqual(pin["opacity"], 1)


class EventVenueViewportTests(TestCase):
    def test_event_covers_canonical_place_and_raw_bookmark_but_keeps_saved_list(self):
        actor = Entity.objects.create(type="user")
        account = Account.objects.create(entity=actor, username="venue-test", email="venue@example.com")
        coordinates = {"latitude": 14.6, "longitude": 121.0}
        place = Place.objects.create(name="Harbor Coffee", provider="geoapify", external_id="harbor-cafe",
            type="amenity", **coordinates)
        saved = Item.objects.create(name="Meeting point", entity=actor, audience="private", **coordinates)
        pin = {"id": "pin:14.600000,121.000000", "place_id": None, **coordinates}
        factory = APIRequestFactory()

        def get(view, path, query):
            request = factory.get(path, query)
            force_authenticate(request, user=account)
            request.entity = actor
            response = view.as_view()(request)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        bounds = {"west": 120.9, "east": 121.1, "south": 14.5, "north": 14.7, "zoom": 17, "include_events": "true"}
        with (patch("event.feature.enabled", return_value=True),
              patch("event.map_feed.event_pins", return_value=[pin]) as pins):
            baseline = get(ItemViewportView, "/items/viewport/", {**bounds, "include_events": "false"})
            self.assertIn(str(place.pk), [row["place_id"] for row in baseline["places"]])
            self.assertIn(str(saved.pk), [row["id"] for row in baseline["items"]])
            viewport = get(ItemViewportView, "/items/viewport/", bounds)
            self.assertEqual(viewport["event_pins"], [pin])
            self.assertEqual(viewport["places"], [])
            self.assertEqual(viewport["items"], [])
            bookmarks = get(ItemListView, "/items/", {"scope": "mine"})
            self.assertIn(str(saved.pk), [row["id"] for row in bookmarks["results"]])
            pins.return_value = []
            viewport = get(ItemViewportView, "/items/viewport/", bounds)
            self.assertIn(str(place.pk), [row["place_id"] for row in viewport["places"]])
            self.assertIn(str(saved.pk), [row["id"] for row in viewport["items"]])
