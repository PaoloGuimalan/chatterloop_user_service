from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community.models import Realm
from entity.models import Entity
from event.map_feed import event_pins
from event.models import OccurrenceOverride, Series
from event.presentation import occurrence_venue
from event.schedule import occurrence_for
from event.serializers import SeriesInput
from event.views import OccurrenceView
from event.writes import venue_from_input
from maps.models import Item, Place
from user.models import Account


class EventVenueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = Entity.objects.create(type="user")
        cls.account = Account.objects.create(entity=cls.actor, username="event-venue", email="venue@example.com")
        cls.place = Place.objects.create(name="Harbor Coffee", address="47 Marina View", provider="geoapify",
            external_id="cafe", latitude=14.6, longitude=121)
        cls.linked = Item.objects.create(entity=cls.actor, name="Coffee meetup", address="Patio entrance",
            place=cls.place, latitude=14.6, longitude=121)
        cls.raw = Item.objects.create(entity=cls.actor, name="Trail stop", address="End of the footpath",
            latitude=14.7, longitude=121)

    def series(self, **venue):
        realm = Realm.objects.create(entity=Entity.objects.create(type="realm"), type="event",
            name="Coffee ride", created_by=self.actor)
        start = timezone.now() + timedelta(minutes=30)
        return Series.objects.create(realm=realm, host_entity=self.actor, title=realm.name,
            starts_at=start, ends_at=start + timedelta(hours=1), time_zone="UTC", **venue)

    def test_each_venue_source_saves_the_expected_links(self):
        cases = (
            ({"map_item_id": self.linked.pk}, self.linked.pk, self.place.pk, None),
            ({"map_item_id": self.raw.pk}, self.raw.pk, None, None),
            ({"place_id": self.place.pk}, None, self.place.pk, None),
            ({"latitude": 14.8, "longitude": 121}, None, None, 14.8),
            (None, None, None, None),
        )
        for selection, item_id, place_id, latitude in cases:
            with self.subTest(selection=selection):
                event = self.series(**venue_from_input(selection, self.actor))
                self.assertEqual((event.map_item_id, event.place_id, event.pin_latitude), (item_id, place_id, latitude))
                if item_id:
                    self.assertEqual((event.venue_label, event.venue_address), ("", ""))
                    self.assertNotIn("map_item_id", occurrence_venue(event))

    def test_bookmark_venue_tracks_item_and_viewport_after_move(self):
        event = self.series(**venue_from_input({"map_item_id": self.raw.pk}, self.actor))
        Item.objects.filter(pk=self.raw.pk).update(latitude=15, name="New trail stop")
        event.refresh_from_db()
        self.assertEqual(occurrence_venue(event)["latitude"], 15)
        self.assertEqual(occurrence_venue(event)["label"], "New trail stop")
        bounds = {"west": 120.9, "east": 121.1, "south": 14.9, "north": 15.1}
        pin, = event_pins(self.actor, bounds)
        self.assertEqual(pin["map_item_ids"], {str(self.raw.pk)})
        self.assertNotIn("map_item_id", pin["events"][0]["venue"])
        self.assertEqual(event_pins(self.actor, {**bounds, "south": 14.65, "north": 14.75}), [])

    def test_changing_instructions_keeps_links_on_series_and_occurrence(self):
        event = self.series(**venue_from_input({"map_item_id": self.linked.pk}, self.actor), repeat_frequency="daily")
        form = SeriesInput(event, data={"venue": {"instructions": "Side gate"}}, partial=True, context={"actor": self.actor})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.validated_data, {"venue_instructions": "Side gate"})

        slot = event.starts_at.date()
        request = APIRequestFactory().patch("/", {"venue": {"instructions": "Upstairs"}}, format="json")
        force_authenticate(request, user=self.account)
        request.entity = self.actor
        with patch("event.views.enabled", return_value=True):
            response = OccurrenceView.as_view()(request, event_id=event.pk, slot=slot.isoformat())
        self.assertEqual(response.status_code, 200, response.data)
        override = event.overrides.get(original_local_date=slot)
        self.assertFalse(override.override_venue)
        self.assertEqual(response.data["venue"]["instructions"], "Upstairs")
        self.assertEqual(response.data["venue"]["place_id"], str(self.place.pk))
        self.assertEqual(event.map_item_id, self.linked.pk)

    def test_raw_database_delete_preserves_series_and_occurrence_venues(self):
        event = self.series(**venue_from_input({"map_item_id": self.linked.pk}, self.actor))
        override = OccurrenceOverride.objects.create(series=event, original_local_date=event.starts_at.date(),
            override_venue=True, map_item_override=self.raw)
        map_item_pk = Item._meta.pk
        with connection.cursor() as cursor:
            for item in (self.linked, self.raw):
                cursor.execute("DELETE FROM map_item WHERE id = %s", [map_item_pk.get_db_prep_value(item.pk, connection)])
        event.refresh_from_db()
        override.refresh_from_db()
        self.assertIsNone(event.map_item_id)
        self.assertIsNone(override.map_item_override_id)
        self.assertEqual(event.place_id, self.place.pk)
        self.assertEqual(event.venue_label, self.linked.name)
        venue = occurrence_venue(event, occurrence_for(event, override.original_local_date, override))
        self.assertEqual((venue["latitude"], venue["label"]), (self.raw.latitude, self.raw.name))

    def test_backfill_links_matching_snapshots_and_preserves_uncertain_ones(self):
        event = self.series(place=self.place, venue_label=self.linked.name, venue_address=self.linked.address)
        direct_place = self.series(place=self.place, venue_label=self.place.name, venue_address=self.place.address)
        Item.objects.create(entity=self.actor, name="Dropped pin", latitude=14.8, longitude=121)
        direct_pin = self.series(pin_latitude=14.8, pin_longitude=121, venue_label="Dropped pin")
        for _ in range(2):
            Item.objects.create(entity=self.actor, name="Ambiguous", latitude=14.9, longitude=121)
        ambiguous = self.series(pin_latitude=14.9, pin_longitude=121, venue_label="Ambiguous")
        override = OccurrenceOverride.objects.create(series=event, original_local_date=event.starts_at.date(),
            override_venue=True, pin_latitude_override=self.raw.latitude, pin_longitude_override=self.raw.longitude,
            venue_label_override=self.raw.name, venue_address_override=self.raw.address)

        migration = import_module("event.migrations.0003_backfill_event_map_item_venues")
        editor = SimpleNamespace(connection=connection)
        migration.backfill_map_item_venues(apps, editor)
        event.refresh_from_db()
        override.refresh_from_db()
        for unchanged in (direct_place, direct_pin, ambiguous):
            unchanged.refresh_from_db()
            self.assertIsNone(unchanged.map_item_id)
        self.assertEqual((event.map_item_id, event.place_id, event.venue_label), (self.linked.pk, self.place.pk, ""))
        self.assertEqual((override.map_item_override_id, override.pin_latitude_override), (self.raw.pk, None))
        self.assertEqual(ambiguous.pin_latitude, 14.9)

        migration.restore_venue_snapshots(apps, editor)
        event.refresh_from_db()
        override.refresh_from_db()
        self.assertEqual((event.map_item_id, event.venue_label), (None, self.linked.name))
        self.assertEqual((override.map_item_override_id, override.pin_latitude_override), (None, self.raw.latitude))
