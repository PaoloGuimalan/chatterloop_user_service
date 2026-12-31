from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.http import Http404
from django.test import SimpleTestCase
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from event.models import Series
from event.views import ProfileEventsView


class ProfileEventsTests(SimpleTestCase):
    def test_only_visible_series_supply_upcoming_rows_and_private_venue_stays_hidden(self):
        now = datetime(2027, 1, 9, 8, tzinfo=UTC)
        request = Request(APIRequestFactory().get("/api/events/profiles/owner/", {"page_size": 2}))
        request.entity = SimpleNamespace(pk="viewer")

        def event(id, start, host="owner", access="public", **changes):
            return Series(pk=id, title=id, host_entity_id=host, access=access,
                          starts_at=now + timedelta(hours=start), ends_at=now + timedelta(hours=start + 1),
                          time_zone="UTC", **changes)

        later = event("later", 8, repeat_frequency="daily")
        inaccessible = event("hidden", 0)
        first = event("first", 1, host="another", access="private", venue_label="Private venue")
        finished = event("finished", -2)
        canceled = event("canceled", 0, canceled_at=now)
        rows = MagicMock()
        rows.filter.return_value = rows
        rows.select_related.return_value = rows
        rows.prefetch_related.return_value = [later, inaccessible, first, finished, canceled]
        for row in rows.prefetch_related.return_value:
            row._prefetched_objects_cache = {"overrides": []}

        def event_access(series, actor):
            if series.pk == "hidden":
                raise Http404
            return False, False

        with patch("event.views.Series.objects.filter", return_value=rows), \
             patch.object(ProfileEventsView, "profile_owner", return_value={"id": "owner", "type": "user"}), \
             patch("event.views.event_access", side_effect=event_access), \
             patch("event.views.timezone.now", return_value=now):
            response = ProfileEventsView().get(request, "owner")

        self.assertEqual(response.data["count"], 2)
        self.assertEqual([row["id"] for row in response.data["results"]], ["first", "later"])
        self.assertEqual([row["relation"] for row in response.data["results"]], ["joined", "hosted"])
        self.assertIsNone(response.data["results"][0]["venue_label"])
        self.assertEqual(response.data["results"][1]["occurrence_id"], "2027-01-09")

    def test_private_profile_requires_existing_profile_access(self):
        account = SimpleNamespace(is_private=True, entity=object())
        with patch("event.views.is_blocked", return_value=False), \
             patch("event.views.Account.objects.select_related") as accounts, \
             patch("event.views.get_profile_relationship_state", return_value={"can_view": False}):
            accounts.return_value.filter.return_value.first.return_value = account
            with self.assertRaises(Http404):
                ProfileEventsView.profile_owner("owner", object())
