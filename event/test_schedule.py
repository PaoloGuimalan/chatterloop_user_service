from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from zoneinfo import ZoneInfo

from event.schedule import in_range, next_occurrence, occurrence_for


def make_series(**values):
    fields = dict(starts_at=datetime(2026, 3, 2, 0, tzinfo=UTC), ends_at=datetime(2026, 3, 2, 1, tzinfo=UTC),
        time_zone="Asia/Manila", repeat_frequency="weekly", repeat_weekdays=[0, 1, 2, 3, 4], canceled_at=None)
    fields.update(values)
    return SimpleNamespace(**fields)


def make_override(day, **values):
    fields = dict(original_local_date=day, starts_at_override=None, ends_at_override=None,
        time_zone_override=None, canceled_at=None)
    fields.update(values)
    return SimpleNamespace(**fields)


class EventScheduleTests(TestCase):
    def test_configured_start_date_is_retained_when_weekday_repeats_begin_later(self):
        series = make_series(repeat_weekdays=[2])
        start = datetime(2026, 3, 2, tzinfo=UTC)
        items = in_range(series, start, start + timedelta(days=6), overrides=[])
        self.assertEqual([item.slot.day for item in items], [2, 4])

    def test_weekdays_are_generated_and_a_moved_date_keeps_its_slot(self):
        day = date(2026, 3, 4)
        moved = make_override(day, starts_at_override=datetime(2026, 3, 5, 1, tzinfo=UTC),
            ends_at_override=datetime(2026, 3, 5, 2, tzinfo=UTC))
        items = in_range(make_series(), datetime(2026, 3, 5, tzinfo=UTC),
            datetime(2026, 3, 8, tzinfo=UTC), overrides=[moved])
        self.assertEqual([item.slot.day for item in items], [5, 4, 6])

    def test_canceled_date_does_not_become_next_occurrence(self):
        series = make_series()
        skipped = make_override(date(2026, 3, 4), canceled_at=series.starts_at)
        item = next_occurrence(series, datetime(2026, 3, 3, 2, tzinfo=UTC), overrides=[skipped])
        self.assertEqual(item.slot, date(2026, 3, 5))

    def test_weekly_schedule_retains_local_start_after_daylight_saving(self):
        zone = ZoneInfo("America/New_York")
        series = make_series(starts_at=datetime(2026, 3, 1, 8, tzinfo=zone).astimezone(UTC),
            ends_at=datetime(2026, 3, 1, 9, tzinfo=zone).astimezone(UTC),
            time_zone=zone.key, repeat_weekdays=[6])
        start = occurrence_for(series, date(2026, 3, 8)).starts_at
        self.assertEqual(start, datetime(2026, 3, 8, 12, tzinfo=UTC))

    def test_reminder_cursor_advances_past_an_already_queued_occurrence(self):
        series = make_series()
        now = series.starts_at - timedelta(minutes=33)
        first = next_occurrence(series, now, overrides=[], for_reminder=True)
        second = next_occurrence(series, now, overrides=[], for_reminder=True, after=first.order)
        self.assertEqual(second.slot, date(2026, 3, 3))
        self.assertEqual(second.starts_at - timedelta(hours=1), datetime(2026, 3, 2, 23, tzinfo=UTC))
