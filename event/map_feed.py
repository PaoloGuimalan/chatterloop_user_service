from datetime import timedelta

from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from event.access import event_access, visible_series
from event.models import Series
from event.presentation import event_data, occurrence_venue
from event.schedule import next_occurrence
from maps.item_viewport import _project_latitude


def intersects(bounds, lat, lng):
    west, east = bounds["west"], bounds["east"]
    horizontal = west <= lng <= east if west <= east else lng >= west or lng <= east
    if not horizontal or not bounds["south"] <= lat <= bounds["north"]:
        return False
    adjusted = lng + 360 if west > east and lng < west else lng
    projected = _project_latitude(lat)
    return all(a * adjusted + b * projected >= c - 1e-9 for a, b, c in bounds.get("edges", ()))


def event_pins(actor, bounds, owner=None):
    now = timezone.now()
    rows = visible_series(actor).filter(canceled_at__isnull=True)
    if owner:
        rows = rows.filter(host_entity=owner)
    rows = rows.filter(Q(place__isnull=False) | Q(pin_latitude__isnull=False) |
        Q(overrides__place_override__isnull=False) | Q(overrides__pin_latitude_override__isnull=False)).distinct()
    west, east = bounds["west"], bounds["east"]
    spatial = Q()
    for lat, lng in (("place__latitude", "place__longitude"), ("pin_latitude", "pin_longitude"),
        ("overrides__place_override__latitude", "overrides__place_override__longitude"),
        ("overrides__pin_latitude_override", "overrides__pin_longitude_override")):
        longitude = Q(**{f"{lng}__range": (west, east)}) if west <= east else (
            Q(**{f"{lng}__gte": west}) | Q(**{f"{lng}__lte": east}))
        spatial |= Q(**{f"{lat}__range": (bounds["south"], bounds["north"])}) & longitude
    rows = rows.filter(spatial | Q(joined_event=True))
    groups = {}
    for series in rows.prefetch_related("overrides__place_override"):
        try:
            access = event_access(series, actor)
        except Http404:
            continue
        if series.access != Series.Access.PUBLIC and not any(access):
            continue
        item = next_occurrence(series, now, overrides=series.overrides.all())
        if not item or not (venue := occurrence_venue(series, item)):
            continue
        lat, lng = venue["latitude"], venue["longitude"]
        in_view = intersects(bounds, lat, lng)
        soon = item.starts_at <= now + timedelta(hours=3)
        priority = "main" if access[0] and soon else "high"
        if not in_view and priority != "main":
            continue
        event = event_data(series, actor, item, access=access, at=now, include_meeting=False)
        event.update(effective_priority=priority, opacity=0.75 if series.repeat_frequency != "none" and not soon else 1,
            marker_badge="play" if item.starts_at <= now else "clock")
        key = venue["place_id"] or f"pin:{lat:.6f},{lng:.6f}"
        group = groups.setdefault(key, {"id": key, "place_id": venue["place_id"],
            "latitude": lat, "longitude": lng, "in_view": in_view, "events": []})
        group["events"].append(event)

    for group in groups.values():
        group["events"].sort(key=lambda e: (
            e["effective_priority"] != "main", e["status"] != "live", e["starts_at"], e["id"],
        ))
        representative = group["events"][0]
        group.update(icon="calendar", color="rose", opacity=representative["opacity"],
            effective_priority=representative["effective_priority"],
            marker_badge=representative["marker_badge"], host=representative["host"])
    return list(groups.values())
