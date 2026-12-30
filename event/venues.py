from django.db.models import Prefetch

from event.models import OccurrenceOverride


VENUE_FIELDS = ("place", "map_item", "pin_latitude", "pin_longitude", "venue_label", "venue_address", "venue_instructions")


def venue_overrides():
    return Prefetch("overrides", queryset=OccurrenceOverride.objects.select_related("place_override", "map_item_override"))


def venue_fields(series, override=None):
    if override and override.override_venue:
        return {field: getattr(override, f"{field}_override") for field in VENUE_FIELDS}
    venue = {field: getattr(series, field) for field in VENUE_FIELDS}
    if override and override.venue_instructions_override is not None:
        venue["venue_instructions"] = override.venue_instructions_override
    return venue


def venue_coordinates(venue):
    location = venue["place"] or venue.get("map_item")
    return (location.latitude, location.longitude) if location else (venue["pin_latitude"], venue["pin_longitude"])
