from zoneinfo import ZoneInfo

from django.utils import timezone

from community.models import Invite
from event.access import event_access
from event.models import Series
from event.schedule import occurrence_for
from event.venues import venue_coordinates, venue_fields
from maps.places import place_data


_UNLOADED_INVITE = object()


def occurrence_venue(series, occurrence=None, *, include_map_item=False):
    fields = venue_fields(series, occurrence.override if occurrence else None)
    place, item = fields["place"], fields["map_item"]
    lat, lng = venue_coordinates(fields)
    if lat is None:
        return None
    label = fields["venue_label"] or (item.name if item else "") or (place.name if place else "")
    address = fields["venue_address"] or (item.address if item else "") or (place.address if place else "")
    venue = {"place_id": str(place.pk) if place else None, "place": place_data(place) if place else None,
        "latitude": lat, "longitude": lng, "label": label, "address": address,
        "instructions": fields["venue_instructions"]}
    if include_map_item and item and (not place or item.place_id == place.pk):
        venue["map_item_id"] = str(item.pk)
    return venue


def realm_identity(realm):
    return {"entity_id": realm.entity_id, "realm_id": realm.pk, "type": realm.type,
        "name": realm.name, "profile": realm.profile, "is_verified": realm.is_verified}


def event_host(series):
    parent = series.realm.parent
    if parent and parent.entity_id == series.host_entity_id:
        return realm_identity(parent)
    host = series.host_entity
    if host.type == "realm" and (page := getattr(host, "realms", None)):
        return realm_identity(page)
    account = getattr(host, "users", None)
    return {"entity_id": series.host_entity_id, "realm_id": None, "type": "user",
        "name": (" ".join(filter(None, (account.first_name, account.last_name))) or account.username)
        if account else series.title, "profile": account.profile if account else None,
        "is_verified": bool(account and account.is_badged)}


def conference_data(series):
    room = series.realm.children.filter(type="conference", is_active=True, deletion_requested_at__isnull=True).first()
    return {"id": room.pk, "slug": room.slug, "name": room.name} if room else None


def series_edit_data(series, actor):
    zone = ZoneInfo(series.time_zone)
    data = event_data(series, actor, include_meeting=False)
    data.update(
        parent_id=series.realm.parent_id,
        starts_local=series.starts_at.astimezone(zone).replace(tzinfo=None).isoformat(),
        ends_local=series.ends_at.astimezone(zone).replace(tzinfo=None).isoformat(),
        venue=occurrence_venue(series),
        announcement_audience=series.announcement_audience,
        conference=conference_data(series),
        external_meeting_url=series.external_meeting_url,
    )
    return data


def is_rescheduled(series, occurrence):
    if not occurrence or not occurrence.override or occurrence.override.starts_at_override is None:
        return False
    scheduled = occurrence_for(series, occurrence.slot)
    return scheduled is None or (occurrence.starts_at, occurrence.ends_at) != (scheduled.starts_at, scheduled.ends_at)


def attendance_invites(actor):
    return Invite.objects.filter(target_entity=actor).exclude(status="revoked").order_by("-created_at")


def event_data(series, actor, occurrence=None, *, access=None, at=None, include_meeting=True,
               attendance_invite=_UNLOADED_INVITE):
    joined, manager = access if access is not None else event_access(series, actor)
    parent = series.realm.parent
    event_at = at or timezone.now()
    starts_at = occurrence.starts_at if occurrence else series.starts_at
    ends_at = occurrence.ends_at if occurrence else series.ends_at
    override = occurrence.override if occurrence else None
    canceled = bool(series.canceled_at or (occurrence and occurrence.canceled))
    status = "canceled" if canceled else "ended" if event_at >= ends_at else "live" if event_at >= starts_at else "upcoming"
    can_see_venue = series.access == Series.Access.PUBLIC or joined or manager
    invite = None
    if not joined:
        invite = (attendance_invites(actor).filter(realm_id=series.pk).first()
                  if attendance_invite is _UNLOADED_INVITE else attendance_invite)
    attendance = "joined" if joined else "none"
    if invite and invite.status == "pending":
        attendance = "invited" if invite.kind == "invite" else "request_pending"
    elif invite and invite.kind == "invite" and invite.status == "declined":
        attendance = "invitation_declined"
    result = {
        "id": series.pk, "occurrence_id": occurrence.slot.isoformat() if occurrence else None,
        "title": override.title_override if override and override.title_override is not None else series.title,
        "description": (override.description_override if override and override.description_override is not None else series.description)
            if can_see_venue else None,
        "access": series.access, "status": status, "joined": joined, "can_manage": manager, "attendance": attendance,
        "is_rescheduled": is_rescheduled(series, occurrence),
        "invite_id": str(invite.pk) if attendance in ("invited", "request_pending") else None,
        "can_join": not joined and attendance != "invited" and not canceled and status != "ended" and series.access == Series.Access.PUBLIC,
        "can_request": not joined and attendance not in ("invited", "request_pending") and not canceled and status != "ended" and series.access == Series.Access.PRIVATE,
        "can_leave": joined and str(actor.pk) != str(series.realm.created_by_id),
        "starts_at": starts_at, "ends_at": ends_at, "time_zone": occurrence.time_zone if occurrence else series.time_zone,
        "repeat_frequency": series.repeat_frequency, "repeat_weekdays": series.repeat_weekdays,
        "meeting_format": series.meeting_format if series.access != Series.Access.ONLY_ME else None,
        "host": event_host(series),
        "community": realm_identity(parent) if parent and parent.type == "community" else None,
        "group": realm_identity(parent) if parent and parent.type == "group" else None,
        "venue": occurrence_venue(series, occurrence) if can_see_venue and occurrence else None,
    }
    if include_meeting and (joined or manager) and status not in ("ended", "canceled"):
        if conference := conference_data(series):
            result["conference"] = conference
        result["external_meeting_url"] = series.external_meeting_url
    return result
