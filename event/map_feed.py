from datetime import timedelta

from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from entity.services.blocking import get_blocked_account_ids
from event.access import map_event_access, visible_map_series
from event.models import Series
from event.presentation import attendance_invites, event_data, occurrence_venue
from event.schedule import next_occurrence
from event.venues import venue_overrides
from maps.item_viewport import _project_latitude, point_key
from maps.models import Item


def intersects(bounds, lat, lng):
    west, east = bounds["west"], bounds["east"]
    horizontal = west <= lng <= east if west <= east else lng >= west or lng <= east
    if not horizontal or not bounds["south"] <= lat <= bounds["north"]:
        return False
    adjusted = lng + 360 if west > east and lng < west else lng
    projected = _project_latitude(lat)
    return all(a * adjusted + b * projected >= c - 1e-9 for a, b, c in bounds.get("edges", ()))


def event_pins(actor, bounds, owner=None, *, main_bookmarks=(), blocked=None):
    if actor is None:
        return []
    now = timezone.now()
    blocked = get_blocked_account_ids(actor) if blocked is None else blocked
    rows = visible_map_series(actor, blocked).filter(canceled_at__isnull=True)
    if owner:
        rows = rows.filter(Q(host_entity=owner) |
            Q(realm__parent__type="community", realm__parent__entity=owner))
    occurrence_venue_present = Q(overrides__override_venue=True) & (
        Q(overrides__place_override__isnull=False) | Q(overrides__map_item_override__isnull=False)
        | Q(overrides__pin_latitude_override__isnull=False)
    )
    has_venue = Q(place__isnull=False) | Q(map_item__isnull=False) | Q(pin_latitude__isnull=False) | occurrence_venue_present
    main_place_ids = {item.place_id for item in main_bookmarks if item.place_id}
    main_item_ids = {item.pk for item in main_bookmarks}
    main_points = {point_key(item.latitude, item.longitude) for item in main_bookmarks}
    main_venues = Q(place_id__in=main_place_ids) | Q(map_item_id__in=main_item_ids) | (
        Q(overrides__override_venue=True)
        & (Q(overrides__place_override_id__in=main_place_ids) | Q(overrides__map_item_override_id__in=main_item_ids))
    )
    bookmark_locations = Item.objects.filter(pk__in=main_item_ids)
    west, east = bounds["west"], bounds["east"]
    spatial = Q()
    for source, lat, lng in (
        (Q(), "place__latitude", "place__longitude"),
        (Q(), "pin_latitude", "pin_longitude"),
        (Q(place__isnull=True), "map_item__latitude", "map_item__longitude"),
        (Q(overrides__override_venue=True), "overrides__place_override__latitude", "overrides__place_override__longitude"),
        (Q(overrides__override_venue=True), "overrides__pin_latitude_override", "overrides__pin_longitude_override"),
        (Q(overrides__override_venue=True, overrides__place_override__isnull=True),
            "overrides__map_item_override__latitude", "overrides__map_item_override__longitude"),
    ):
        longitude = Q(**{f"{lng}__range": (west, east)}) if west <= east else (
            Q(**{f"{lng}__gte": west}) | Q(**{f"{lng}__lte": east}))
        nearby = Q(**{f"{lat}__range": (bounds["south"], bounds["north"])}) & longitude
        # Include candidates near a Main bookmark, then apply the same rounded
        # coordinate match used when suppressing the underlying map marker.
        if main_points:
            nearby |= Q(Exists(bookmark_locations.filter(
                latitude__range=(OuterRef(lat) - 0.000001, OuterRef(lat) + 0.000001),
                longitude__range=(OuterRef(lng) - 0.000001, OuterRef(lng) + 0.000001),
            )))
        spatial |= source & nearby
    rows = rows.filter(spatial | main_venues | (Q(joined_event=True) & has_venue)).distinct()
    main_place_keys = {str(pk) for pk in main_place_ids}
    main_item_keys = {str(pk) for pk in main_item_ids}
    groups = {}
    latest_invites = Prefetch(
        "realm__realm_invites", queryset=attendance_invites(actor).only("id", "realm_id", "kind", "status")[:1],
        to_attr="latest_map_invites",
    )
    for series in rows.prefetch_related(venue_overrides(), latest_invites, "host_entity__users", "host_entity__realms"):
        access = map_event_access(series, actor)
        if access is None or (series.access != Series.Access.PUBLIC and not any(access)):
            continue
        item = next_occurrence(series, now, overrides=series.overrides.all())
        if not item or not (venue := occurrence_venue(series, item, include_map_item=True)):
            continue
        lat, lng = venue["latitude"], venue["longitude"]
        in_view = intersects(bounds, lat, lng)
        covers_main = (venue["place_id"] in main_place_keys or venue.get("map_item_id") in main_item_keys
            or point_key(lat, lng) in main_points)
        soon = item.starts_at <= now + timedelta(hours=3)
        priority = "main" if access[0] and soon else "high"
        if not in_view and priority != "main" and not covers_main:
            continue
        invite = next(iter(series.realm.latest_map_invites), None)
        event = event_data(series, actor, item, access=access, at=now, include_meeting=False, attendance_invite=invite)
        event.update(effective_priority=priority, opacity=0.75 if series.repeat_frequency != "none" and not soon else 1,
            marker_badge="play" if item.starts_at <= now else "clock")
        key = venue["place_id"] or f"pin:{lat:.6f},{lng:.6f}"
        group = groups.setdefault(key, {"id": key, "place_id": venue["place_id"],
            "latitude": lat, "longitude": lng, "in_view": in_view, "events": [], "map_item_ids": set(),
            "effective_priority": "high"})
        group["events"].append(event)
        if priority == "main" or covers_main:
            group["effective_priority"] = "main"
        if map_item_id := venue.get("map_item_id"):
            group["map_item_ids"].add(map_item_id)

    for group in groups.values():
        group["events"].sort(key=lambda e: (
            e["effective_priority"] != "main", e["status"] != "live", e["starts_at"], e["id"],
        ))
        representative = group["events"][0]
        group.update(icon="calendar", color="rose", opacity=representative["opacity"],
            marker_badge=representative["marker_badge"], host=representative["host"])
    return list(groups.values())
