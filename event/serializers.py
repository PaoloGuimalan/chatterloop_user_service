from datetime import UTC, timedelta
from math import isfinite
from urllib.parse import urlsplit

from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from event.models import Series
from event.venues import venue_fields
from event.writes import venue_from_input, zone_for


class WallTime(serializers.Field):
    def to_internal_value(self, value):
        if not isinstance(value, str) or value[10:11] not in ("T", " "):
            raise serializers.ValidationError("Use a local ISO date and time without an offset.")
        try:
            parsed = parse_datetime(value)
        except ValueError:
            parsed = None
        if parsed is None or parsed.tzinfo is not None:
            raise serializers.ValidationError("Use a local ISO date and time without an offset.")
        return parsed


class CoordinatesInput(serializers.Serializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90, required=False)
    longitude = serializers.FloatField(min_value=-180, max_value=180, required=False)

    def validate(self, values):
        if any(not isfinite(values[key]) for key in ("latitude", "longitude") if key in values):
            raise serializers.ValidationError("Use finite coordinates.")
        return values


class VenueInput(CoordinatesInput):
    place_id = serializers.UUIDField(required=False)
    place_token = serializers.CharField(max_length=4096, required=False)
    map_item_id = serializers.UUIDField(required=False)
    label = serializers.CharField(max_length=250, allow_blank=True, required=False)
    address = serializers.CharField(max_length=500, allow_blank=True, required=False)
    instructions = serializers.CharField(max_length=5000, allow_blank=True, required=False)


class TimeZoneQuery(CoordinatesInput):
    device_time_zone = serializers.CharField(max_length=128, required=False)

    def validate(self, values):
        if ("latitude" in values) != ("longitude" in values):
            raise serializers.ValidationError("Provide both latitude and longitude.")
        return super().validate(values)


def absolute_range(start, end, zone):
    def convert(value, field):
        try:
            if value.tzinfo:
                return value.astimezone(UTC)
            instant = value.replace(tzinfo=zone).astimezone(UTC)
            local = instant.astimezone(zone).replace(tzinfo=None)
        except OverflowError as exc:
            raise serializers.ValidationError({field: "Choose a date within the supported calendar range."}) from exc
        if local != value:
            raise serializers.ValidationError({field: "Choose a time outside the daylight-saving gap."})
        return instant

    start, end = convert(start, "starts_local"), convert(end, "ends_local")
    if end <= start:
        raise serializers.ValidationError({"ends_local": "Choose an end date and time after the start."})
    if end - start > timedelta(days=366):
        raise serializers.ValidationError({"ends_local": "An event can last up to 366 days."})
    return start, end


class SeriesInput(serializers.Serializer):
    creation_key = serializers.UUIDField(required=False)
    parent_id = serializers.CharField(max_length=150, required=False, allow_null=True)
    host_as = serializers.ChoiceField(choices=("community", "self"), required=False)
    title = serializers.CharField(max_length=160)
    description = serializers.CharField(max_length=12000, allow_blank=True, required=False)
    access = serializers.ChoiceField(choices=Series.Access.choices, default=Series.Access.PUBLIC)
    starts_local = WallTime()
    ends_local = WallTime()
    device_time_zone = serializers.CharField(max_length=128, required=False)
    repeat_frequency = serializers.ChoiceField(choices=Series.Repeat.choices, default=Series.Repeat.NONE)
    repeat_weekdays = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=6), max_length=7, required=False)
    venue = VenueInput(required=False, allow_null=True)
    meeting_format = serializers.ChoiceField(choices=Series.Format.choices, allow_null=True, required=False)
    external_meeting_url = serializers.URLField(max_length=1000, allow_null=True, required=False)
    conference = serializers.ChoiceField(choices=("none", "create", "attach", "external"), required=False)
    conference_id = serializers.CharField(max_length=150, required=False)
    announcement_audience = serializers.ChoiceField(choices=("public", "connections"), allow_null=True, required=False)

    def validate(self, attrs):
        series = self.instance
        access = attrs.get("access", series.access if series else Series.Access.PUBLIC)
        repeat = attrs.get("repeat_frequency", series.repeat_frequency if series else Series.Repeat.NONE)
        days = attrs.get("repeat_weekdays", series.repeat_weekdays if series else [])
        if repeat == Series.Repeat.WEEKLY and not days:
            raise serializers.ValidationError({"repeat_weekdays": "Choose at least one weekday."})
        if "repeat_weekdays" in attrs or "repeat_frequency" in attrs:
            attrs["repeat_weekdays"] = sorted(set(days)) if repeat == Series.Repeat.WEEKLY else []
        if series and "parent_id" in attrs:
            raise serializers.ValidationError({"parent_id": "The host is fixed after creation."})
        if series and "host_as" in attrs:
            raise serializers.ValidationError({"host_as": "The host is fixed after creation."})
        if series and "creation_key" in attrs:
            raise serializers.ValidationError({"creation_key": "The creation key is fixed after creation."})
        if access == Series.Access.ONLY_ME:
            attrs.update(meeting_format=None, external_meeting_url=None, announcement_audience=None, conference="none")
        elif attrs.get("conference") == "external" and not attrs.get("external_meeting_url"):
            raise serializers.ValidationError({"external_meeting_url": "Provide the external meeting URL."})
        elif attrs.get("conference") in ("create", "attach", "none"):
            attrs["external_meeting_url"] = None
        if attrs.get("conference") == "attach" and not attrs.get("conference_id"):
            raise serializers.ValidationError({"conference_id": "Choose a conference."})
        venue = venue_fields(series) if series else {}
        has_venue_input = "venue" in attrs
        venue_input = attrs.pop("venue", None)
        if series and venue_input is not None and venue_input.keys() == {"instructions"}:
            attrs["venue_instructions"] = venue_input["instructions"]
        elif has_venue_input or not series:
            venue = venue_from_input(venue_input, self.context["actor"])
            attrs.update(venue)
        fallback = attrs.pop("device_time_zone", series.time_zone if series else None)
        if not series or any(key in attrs for key in ("place", "meeting_format", "starts_local", "ends_local")):
            zone = zone_for(venue, attrs.get("meeting_format", series.meeting_format if series else None), fallback)
            start = attrs.pop("starts_local", series.starts_at if series else None)
            end = attrs.pop("ends_local", series.ends_at if series else None)
            attrs["starts_at"], attrs["ends_at"] = absolute_range(start, end, zone)
            attrs["time_zone"] = zone.key
        return attrs

    def validate_external_meeting_url(self, value):
        if value and urlsplit(value).scheme not in ("https", "http"):
            raise serializers.ValidationError("Use an HTTPS or HTTP meeting URL.")
        return value


class OccurrenceInput(serializers.Serializer):
    title = serializers.CharField(max_length=160, allow_null=True, required=False)
    description = serializers.CharField(max_length=12000, allow_null=True, allow_blank=True, required=False)
    starts_local = WallTime(required=False)
    ends_local = WallTime(required=False)
    venue = VenueInput(required=False, allow_null=True)
    canceled = serializers.BooleanField(required=False)
