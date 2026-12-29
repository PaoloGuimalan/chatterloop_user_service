from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Occurrence:
    slot: date
    starts_at: datetime
    ends_at: datetime
    time_zone: str
    override: object = None

    @property
    def canceled(self):
        return bool(self.override and self.override.canceled_at)

    @property
    def order(self):
        return self.starts_at, self.slot


def is_slot(series, day):
    first = series.starts_at.astimezone(ZoneInfo(series.time_zone)).date()
    if day < first:
        return False
    if day == first:
        return True
    if series.repeat_frequency == "daily":
        return True
    if series.repeat_frequency == "weekly":
        return day.weekday() in series.repeat_weekdays
    return False


def occurrence_for(series, day, override=None):
    if not override and not is_slot(series, day):
        return None
    zone = ZoneInfo(series.time_zone)
    start = series.starts_at.astimezone(zone)
    end = series.ends_at.astimezone(zone)
    offset = day - start.date()
    # Shift on the civil calendar so weekly meetings retain their local time
    # when the offset changes. Compare the resulting instants in UTC.
    starts_at = (start + offset).astimezone(UTC) if offset else series.starts_at
    ends_at = (end + offset).astimezone(UTC) if offset else series.ends_at
    if override and override.starts_at_override is not None:
        starts_at, ends_at = override.starts_at_override, override.ends_at_override
    if ends_at <= starts_at:
        ends_at = starts_at + (series.ends_at - series.starts_at)
    return Occurrence(day, starts_at, ends_at,
        (override.time_zone_override if override else None) or series.time_zone, override)


def in_range(series, start, end, *, overrides):
    zone = ZoneInfo(series.time_zone)
    duration = series.ends_at - series.starts_at + timedelta(days=1)
    first = max(series.starts_at.astimezone(zone).date(), (start - duration).astimezone(zone).date())
    last = end.astimezone(zone).date()
    by_slot = {item.original_local_date: item for item in overrides}
    candidates = set(by_slot)
    while first <= last:
        if is_slot(series, first):
            candidates.add(first)
        first += timedelta(days=1)
    return sorted((item for day in candidates if (item := occurrence_for(series, day, by_slot.get(day)))
        and item.starts_at < end and item.ends_at > start), key=lambda item: item.order)


def next_occurrence(series, at, *, overrides, for_reminder=False, after=None):
    if series.canceled_at:
        return None
    zone = ZoneInfo(series.time_zone)
    beginning = series.starts_at.astimezone(zone).date()
    reference = max(at, after[0]) if after else at
    lookback = timedelta(0) if for_reminder else series.ends_at - series.starts_at + timedelta(days=1)
    day = max(beginning, (reference - lookback).astimezone(zone).date())
    by_slot = {item.original_local_date: item for item in overrides}

    def eligible(item):
        return (not item.canceled and (item.starts_at if for_reminder else item.ends_at) > at
                and (after is None or item.order > after))

    candidates = [item for slot, override in by_slot.items()
                  if eligible(item := occurrence_for(series, slot, override))]
    if series.repeat_frequency == "none":
        if beginning not in by_slot and eligible(item := occurrence_for(series, beginning)):
            candidates.append(item)
    else:
        # Each override can delay the next ordinary slot by at most one week.
        for _ in range(8 * (len(by_slot) + 2)):
            if day not in by_slot and is_slot(series, day) and eligible(item := occurrence_for(series, day)):
                candidates.append(item)
                break
            day += timedelta(days=1)
    return min(candidates, key=lambda item: item.order, default=None)
