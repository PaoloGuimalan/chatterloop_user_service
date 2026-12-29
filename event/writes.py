from datetime import timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from community.access import lock_realm_mutation
from community.models import Member, Realm
from entity.models import Entity
from entity.roles import get_default_role
from event.access import can_create_for
from event.models import Series
from event.schedule import next_occurrence
from maps.item_access import ItemAccess
from maps.places import resolve_place


@lru_cache(maxsize=1)
def timezone_finder():
    from timezonefinder import TimezoneFinder
    return TimezoneFinder()


def zone_for(venue, meeting_format, fallback):
    place = venue["place"]
    lat = place.latitude if place else venue["pin_latitude"]
    lng = place.longitude if place else venue["pin_longitude"]
    zone = timezone_finder().timezone_at_land(lat=lat, lng=lng) if lat is not None and meeting_format != "online" else None
    zone = zone or fallback
    if not zone:
        raise ValidationError({"device_time_zone": "The device time zone is required when the venue has no time zone."})
    try:
        return ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValidationError({"device_time_zone": "Provide a valid IANA time zone."}) from exc


def venue_from_input(data, actor):
    values = dict(place=None, pin_latitude=None, pin_longitude=None, venue_label="", venue_address="", venue_instructions="")
    if data is None:
        return values
    place_id = data.get("place_id")
    token = data.get("place_token")
    bookmark_id = data.get("map_item_id")
    lat, lng = data.get("latitude"), data.get("longitude")
    if (lat is None) != (lng is None) or sum(bool(x) for x in (place_id, token, bookmark_id, lat is not None)) > 1:
        raise ValidationError({"venue": "Choose one Place, saved item, or complete coordinate pair."})
    if bookmark_id:
        item = ItemAccess(actor).visible_items().filter(pk=bookmark_id).first()
        if not item:
            raise ValidationError({"venue": "This saved item is unavailable."})
        values.update(place=item.place, venue_label=item.name, venue_address=item.address)
        if not item.place_id:
            values.update(pin_latitude=item.latitude, pin_longitude=item.longitude)
    elif place_id or token:
        values["place"] = resolve_place(place_id=place_id, place_token=token)
    elif lat is not None:
        values.update(pin_latitude=lat, pin_longitude=lng, venue_label="Dropped pin")
    values.update({f"venue_{key}": data[key] for key in ("label", "address", "instructions") if key in data})
    return values


def reminder_pointer(series, at, *, after=None):
    occurrence = next_occurrence(series, at, overrides=series.overrides.all(), for_reminder=True, after=after)
    series.next_reminder_at = occurrence.starts_at - timedelta(hours=1) if occurrence else None
    series.next_reminder_slot = occurrence.slot if occurrence else None


@transaction.atomic
def create_series(actor, values, parent):
    if parent:
        parent = lock_realm_mutation(parent, actor)
    if not can_create_for(actor, parent):
        raise PermissionDenied("You cannot create an event for this host.")
    host = parent.entity if parent else actor
    realm = Realm.objects.create(entity=Entity.objects.create(type="realm"), name=values["title"][:150],
        created_by=actor, type="event", parent=parent, is_private=values["access"] != Series.Access.PUBLIC)
    Member.objects.create(entity=actor, realm=realm, added_by=actor, role=get_default_role("owner", realm=realm))
    series = Series.objects.create(realm=realm, host_entity=host, **values)
    reminder_pointer(series, timezone.now())
    series.save(update_fields=["next_reminder_at", "next_reminder_slot"])
    return series


def configure_conference(series, actor, mode, room_id):
    bound = Realm.objects.filter(type="conference", parent_id=series.pk).first()
    if not mode:
        return
    if mode == "external" and bound:
        raise ValidationError({"conference": "Remove the linked conference before using an external link."})
    if mode in ("create", "attach") and series.external_meeting_url:
        raise ValidationError({"conference": "Use one conference option."})
    if mode == "create" and not bound:
        room = Realm.objects.create(entity=Entity.objects.create(type="realm"), name=series.title[:150],
            type="conference", created_by=actor, parent=series.realm, is_private=True)
        room.slug = f"event-{room.pk}"
        room.save(update_fields=["slug"])
        Member.objects.create(entity=actor, realm=room, added_by=actor, role=get_default_role("owner", realm=room))
    elif mode == "attach":
        room = Realm.objects.select_for_update().filter(pk=room_id, type="conference", is_active=True,
            deletion_requested_at__isnull=True).first()
        if (not room or room.parent_id not in (None, series.pk) or (bound and bound.pk != room.pk)
                or not Member.objects.filter(realm=room, entity=actor, role__is_default=True, role__code="owner").exists()):
            raise ValidationError({"conference": "Choose an available conference you own."})
        room.parent = series.realm
        room.is_private = True
        room.save(update_fields=["parent", "is_private"])
    elif mode == "none" and bound:
        bound.parent = None
        bound.save(update_fields=["parent"])
