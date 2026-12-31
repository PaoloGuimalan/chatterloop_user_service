from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase

from newsfeed.moment_views import _moment_preview, _shared_previews


class EventMomentPreviewTests(SimpleTestCase):
    def test_tray_resolves_the_selected_occurrence_and_host_without_venue_details(self):
        start = datetime(2027, 1, 10, 8, tzinfo=UTC)
        moment = SimpleNamespace(
            post_id="moment-1", file_type="shared_event", caption="See you there",
            date_posted=start, expires_at=start, references=SimpleNamespace(all=list),
            details={"shared_event": {"event_id": "walk", "occurrence_id": "2027-01-09"}},
        )
        account = SimpleNamespace(first_name="Maya", last_name="Santos", username="maya", profile=None, is_badged=True)
        series = SimpleNamespace(title="Sketch walk", realm=SimpleNamespace(parent=None),
                                 host_entity_id="maya", host_entity=SimpleNamespace(type="user", users=account))
        occurrence = SimpleNamespace(
            starts_at=start, override=SimpleNamespace(title_override="Sunday sketch walk"),
        )
        with (
            patch("event.feature.enabled", return_value=True),
            patch("event.models.Series.objects") as event_manager,
            patch("event.access.event_access") as check_access,
            patch("event.views.slot_data", return_value=occurrence) as get_slot,
        ):
            event_manager.select_related.return_value.exclude.return_value.in_bulk.return_value = {"walk": series}
            result = _moment_preview(moment, _shared_previews("viewer", [moment], include_event_tiles=True)[moment.post_id])

            self.assertEqual(result["event_preview"], {
                "title": "Sunday sketch walk", "starts_at": start,
                "host": {"entity_id": "maya", "realm_id": None, "type": "user",
                         "name": "Maya Santos", "profile": None, "is_verified": True},
            })
            self.assertIsNone(result["thumbnail"])
            check_access.assert_called_once_with(series, "viewer")
            get_slot.assert_called_once_with(series, date(2027, 1, 9))

            check_access.side_effect = Http404
            get_slot.reset_mock()
            result = _moment_preview(moment, _shared_previews("viewer", [moment], include_event_tiles=True)[moment.post_id])

            self.assertIsNone(result["event_preview"])
            get_slot.assert_not_called()
