from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community.models import Invite, Member, Realm
from entity.models import Block, Entity, Follow
from entity.roles import get_default_role
from event.map_feed import event_pins
from event.models import OccurrenceOverride, Series
from event.presentation import occurrence_venue
from event.schedule import occurrence_for
from event.serializers import SeriesInput
from event.views import OccurrenceView
from event.writes import venue_from_input
from maps.item_views import ItemViewportView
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

    def series(self, *, starts_in=timedelta(minutes=30), creator=None, host=None, parent=None, **venue):
        creator = creator or self.actor
        realm = Realm.objects.create(entity=Entity.objects.create(type="realm"), type="event",
            name="Coffee ride", created_by=creator, parent=parent)
        start = timezone.now() + starts_in
        return Series.objects.create(realm=realm, host_entity=host or creator, title=realm.name,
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

    def viewport(self, bounds, account=None):
        account = account or self.account
        request = APIRequestFactory().get("/items/viewport/", {**bounds, "zoom": 17, "include_events": "true"})
        force_authenticate(request, user=account)
        request.entity = account.entity
        with patch("event.feature.enabled", return_value=True):
            result = ItemViewportView.as_view()(request)
        self.assertEqual(result.status_code, 200, result.data)
        return result.data

    def test_main_bookmark_keeps_tomorrows_event_marker_when_panning(self):
        Item.objects.filter(pk=self.linked.pk).update(priority=Item.Priority.MAIN)
        event = self.series(starts_in=timedelta(days=1), repeat_frequency="daily",
            **venue_from_input({"map_item_id": self.linked.pk}, self.actor))
        local = {"west": 120.9, "east": 121.1, "south": 14.5, "north": 14.65}
        distant = {**local, "west": 122, "east": 123}

        for bounds in (local, distant):
            with self.subTest(bounds=bounds):
                result = self.viewport(bounds)
                pin, = result["event_pins"]
                self.assertEqual(pin["id"], str(self.place.pk))
                self.assertEqual((pin["effective_priority"], pin["marker_badge"], pin["opacity"]), ("main", "clock", 0.75))
                self.assertEqual(pin["events"][0]["effective_priority"], "high")
                self.assertEqual(result["places"], [])
                self.assertNotIn(str(self.linked.pk), [item["id"] for item in result["items"]])

        other_actor = Entity.objects.create(type="user")
        other = Account.objects.create(entity=other_actor, username="venue-attendee", email="attendee@example.com")
        Member.objects.create(entity=other_actor, realm=event.realm, added_by=self.actor,
            role=get_default_role("member", realm=event.realm))
        self.assertEqual(self.viewport(distant, other)["event_pins"], [])
        attendee_pin, = self.viewport(local, other)["event_pins"]
        self.assertEqual(attendee_pin["effective_priority"], "high")

        Series.objects.filter(pk=event.pk).update(canceled_at=timezone.now())
        result = self.viewport(distant)
        self.assertEqual(result["event_pins"], [])
        self.assertIn(str(self.linked.pk), [item["id"] for item in result["items"]])

    def test_viewport_query_count_stays_constant_as_event_count_grows(self):
        parent = Realm.objects.create(entity=Entity.objects.create(type="realm"), type="community",
            name="Coffee riders", created_by=self.actor)
        viewer = Account.objects.create(entity=Entity.objects.create(type="user"), username="pin-viewer",
            email="pin-viewer@example.com")
        Member.objects.create(entity=viewer.entity, realm=parent, added_by=self.actor,
            role=get_default_role("member", realm=parent))
        self.series(parent=parent, place=self.place)
        bounds = {"west": 120.9, "east": 121.1, "south": 14.5, "north": 14.65}

        with CaptureQueriesContext(connection) as single:
            one = self.viewport(bounds, viewer)
        self.assertEqual(len(one["event_pins"][0]["events"]), 1)

        for _ in range(7):
            self.series(parent=parent, place=self.place)

        with CaptureQueriesContext(connection) as multiple:
            eight = self.viewport(bounds, viewer)
        self.assertEqual(len(eight["event_pins"][0]["events"]), 8)
        self.assertEqual(len(multiple), len(single))

    def test_viewport_batches_invites_and_preserves_private_and_host_access(self):
        parent = Realm.objects.create(entity=Entity.objects.create(type="realm"), type="page", is_private=True,
            name="Coffee rides", created_by=self.actor)
        viewer = Account.objects.create(entity=Entity.objects.create(type="user"), username="pin-member",
            email="pin-member@example.com")
        public = self.series(parent=parent, host=parent.entity, place=self.place, announcement_audience="connections")
        private = self.series(parent=parent, place=self.place, access=Series.Access.PRIVATE)
        Follow.objects.create(follower=viewer.entity, followee=parent.entity, status=True)
        now = timezone.now()
        invited = Invite.objects.create(realm=public.realm, target_entity=viewer.entity, created_by=self.actor,
            created_at=now - timedelta(minutes=1))
        latest = Invite.objects.create(realm=public.realm, target_entity=viewer.entity, created_by=self.actor,
            kind="request", created_at=now)
        Invite.objects.create(realm=public.realm, target_entity=viewer.entity, created_by=self.actor,
            status="revoked", created_at=now + timedelta(minutes=1))
        Invite.objects.create(realm=private.realm, target_entity=viewer.entity, created_by=self.actor)
        bounds = {"west": 120.9, "east": 121.1, "south": 14.5, "north": 14.65}

        public_pin, = self.viewport(bounds, viewer)["event_pins"][0]["events"]
        self.assertEqual(public_pin["id"], public.pk)
        self.assertEqual((public_pin["attendance"], public_pin["invite_id"]), ("request_pending", str(latest.pk)))

        invited.delete()
        self.assertEqual(self.viewport(bounds, viewer)["event_pins"], [])

        Member.objects.create(entity=viewer.entity, realm=private.realm, added_by=self.actor,
            role=get_default_role("member", realm=private.realm))
        private_pin, = self.viewport(bounds, viewer)["event_pins"][0]["events"]
        self.assertEqual((private_pin["id"], private_pin["attendance"]), (private.pk, "joined"))

        Follow.objects.filter(follower=viewer.entity, followee=parent.entity).update(status=False)
        self.assertEqual(self.viewport(bounds, viewer)["event_pins"], [])
        Follow.objects.filter(follower=viewer.entity, followee=parent.entity).update(status=True)
        Invite.objects.create(realm=public.realm, target_entity=viewer.entity, created_by=self.actor)
        self.assertEqual(len(self.viewport(bounds, viewer)["event_pins"][0]["events"]), 2)

        Account.objects.filter(pk=viewer.pk).update(is_active=False)
        self.assertEqual(self.viewport(bounds, viewer)["event_pins"], [])
        Account.objects.filter(pk=viewer.pk).update(is_active=True)
        Block.objects.create(blocker=self.actor, blocked=viewer.entity)
        self.assertEqual(self.viewport(bounds, viewer)["event_pins"], [])

    def test_main_dropped_pin_matches_occurrence_venue_by_rounded_coordinates(self):
        Item.objects.filter(pk=self.raw.pk).update(priority=Item.Priority.MAIN)
        event = self.series(starts_in=timedelta(days=1), repeat_frequency="daily")
        OccurrenceOverride.objects.create(series=event, original_local_date=event.starts_at.date(),
            override_venue=True, pin_latitude_override=self.raw.latitude + 0.0000001,
            pin_longitude_override=self.raw.longitude)

        distant = {"west": 122, "east": 123, "south": 14.6, "north": 14.8}
        result = self.viewport(distant)
        pin, = result["event_pins"]
        self.assertEqual(pin["effective_priority"], "main")
        self.assertEqual(result["items"], [])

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
