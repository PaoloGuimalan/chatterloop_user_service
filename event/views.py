from datetime import date, timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from community.access import active_realms, lock_realm_mutation
from community.invite_review import transition_invite
from community.invite_rules import InviteError
from community.invites import create_invite
from community.models import Invite, Member, Realm
from community.posts import can_read_community
from community.serializers import InviteSerializer, RealmMemberSerializer
from entity.permissions import Permission
from entity.services.blocking import is_blocked
from entity.services.follows import get_profile_relationship_state
from entity.services.permission_resolver import has_active_permission
from event.access import (
    COMMUNITY_HOST_PERMISSIONS, HOST_TYPES, eligible_community_event_hosts, event_access,
    host_scope, memberships, require_management, visible_series,
)
from event.announcements import enqueue_announcement, refresh_group_announcement, set_announcement
from event.feature import enabled
from event.models import OccurrenceOverride, Series
from event.notifications import (
    JOIN_REQUEST, MEMBER_JOINED, UPDATED, acknowledge_activity, history_page, queue_activity, queue_request_settlement,
)
from event.presentation import conference_data, event_data, occurrence_venue, series_edit_data
from event.schedule import in_range, is_slot, next_occurrence, occurrence_for
from event.serializers import OccurrenceInput, SeriesInput, TimeZoneQuery, absolute_range
from event.venues import venue_overrides
from event.writes import configure_conference, create_series, reminder_pointer, venue_from_input, zone_for
from user.models import Account


class EventPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 50


class EventAPI(APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if getattr(request, "entity", None) is None or not enabled():
            raise Http404("Calendar unavailable.")

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def series(self, request, event_id, *, write=False):
        series = get_object_or_404(Series.objects.select_related("realm__parent", "place", "map_item"), pk=event_id)
        if write:
            lock_realm_mutation(series.realm, request.entity)
            series = Series.objects.select_for_update(of=("self",)).select_related("realm__parent", "place", "map_item").get(pk=event_id)
        event_access(series, request.entity)
        return series


def slot_data(series, slot=None):
    overrides = series.overrides.select_related("place_override", "map_item_override")
    if slot:
        override = overrides.filter(original_local_date=slot).first()
        item = occurrence_for(series, slot, override)
        if not item:
            raise Http404("Occurrence unavailable.")
        return item
    first = series.starts_at.astimezone(ZoneInfo(series.time_zone)).date()
    return next_occurrence(series, timezone.now(), overrides=overrides) or occurrence_for(
        series, first, overrides.filter(original_local_date=first).first())


class CalendarRange(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    scope = serializers.ChoiceField(choices=("all", "hosted", "joined", "invitations"), default="all")

    def validate(self, values):
        span = values["end"] - values["start"]
        if not timedelta(0) < span <= timedelta(days=93):
            raise ValidationError("Choose a calendar range of up to 93 days.")
        return values


class ProfileEventsView(EventAPI):
    def get(self, request, entity_id):
        scope = serializers.ChoiceField(choices=("all", "hosted", "joined")).run_validation(
            request.query_params.get("scope", "all"),
        )
        actor = request.entity
        owner = self.profile_owner(entity_id, actor)
        hosted = Q(host_entity_id=entity_id)
        if owner["type"] == "community":
            hosted |= Q(realm__parent__type="community", realm__parent__entity_id=entity_id)
        joined = Q(realm_id__in=memberships(entity_id).values("realm_id"))
        relation = {"hosted": hosted, "joined": joined & ~hosted, "all": hosted | joined}[scope]
        at = timezone.now()
        rows = Series.objects.filter(
            relation,
            realm_id__in=active_realms(Realm.objects.filter(type="event")).values("pk"),
            canceled_at__isnull=True,
        ).filter(
            Q(ends_at__gt=at) | ~Q(repeat_frequency=Series.Repeat.NONE)
            | Q(Exists(OccurrenceOverride.objects.filter(series_id=OuterRef("realm_id"), ends_at_override__gt=at))),
        )

        upcoming = []
        for series in rows.select_related("realm__parent", "place", "map_item").prefetch_related(venue_overrides()):
            try:
                attendee, manager = event_access(series, actor)
            except Http404:
                continue
            occurrence = next_occurrence(series, at, overrides=series.overrides.all())
            if occurrence is not None:
                upcoming.append((occurrence, series, attendee or manager or series.access == Series.Access.PUBLIC))

        upcoming.sort(key=lambda entry: (entry[0].starts_at, str(entry[1].pk), entry[0].slot))
        paginator = EventPagination()
        results = []
        for occurrence, series, can_see_venue in paginator.paginate_queryset(upcoming, request):
            override = occurrence.override
            venue = occurrence_venue(series, occurrence) if can_see_venue else None
            is_hosted = str(series.host_entity_id) == entity_id
            if not is_hosted and owner["type"] == "community":
                parent = series.realm.parent
                is_hosted = bool(parent and parent.type == "community" and str(parent.entity_id) == entity_id)
            results.append({
                "id": str(series.pk),
                "occurrence_id": occurrence.slot.isoformat(),
                "title": override.title_override if override and override.title_override is not None else series.title,
                "starts_at": occurrence.starts_at,
                "ends_at": occurrence.ends_at,
                "access": series.access,
                "venue_label": venue["label"] if venue else None,
                "relation": "hosted" if is_hosted else "joined",
            })
        response = paginator.get_paginated_response(results)
        response.data["owner"] = owner
        return response

    @staticmethod
    def profile_owner(entity_id, actor):
        if len(entity_id) > 40 or is_blocked(actor, entity_id):
            raise Http404("Profile unavailable.")
        account = Account.objects.select_related("entity").filter(
            entity_id=entity_id, is_active=True, is_verified=True, user_type="user",
        ).first()
        if account:
            if account.is_private and not get_profile_relationship_state(actor, account.entity)["can_view"]:
                raise Http404("Profile unavailable.")
            return {"id": entity_id, "type": "user", "handle": account.username, "profile": account.profile,
                    "name": " ".join(filter(None, (account.first_name, account.last_name))) or account.username}
        realm = active_realms(Realm.objects.filter(entity_id=entity_id, type__in=("page", "community"))).first()
        if not realm:
            raise Http404("Profile unavailable.")
        can_read = can_read_community(realm, actor) if realm.type == "community" else host_scope(realm, actor)
        if not can_read and str(actor.pk) != entity_id:
            raise Http404("Profile unavailable.")
        return {"id": entity_id, "type": realm.type, "handle": realm.slug or str(realm.pk),
                "name": realm.name, "profile": realm.profile}


class CalendarView(EventAPI):
    def get(self, request):
        query = CalendarRange(data=request.query_params)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        actor = request.entity
        rows = visible_series(actor).prefetch_related(venue_overrides())
        scope = values["scope"]
        if scope == "hosted":
            rows = rows.filter(Q(realm__created_by=actor) | Q(host_entity=actor))
        elif scope == "joined":
            rows = rows.filter(joined_event=True)
        elif scope == "invitations":
            rows = rows.filter(invited_event=True)
        else:
            rows = rows.filter(Q(realm__created_by=actor) | Q(host_entity=actor) | Q(joined_event=True) | Q(invited_event=True))
        results = []
        at = timezone.now()
        for series in rows.filter(Q(starts_at__lt=values["end"]) | Q(overrides__starts_at_override__lt=values["end"])).distinct():
            try:
                access = event_access(series, actor)
            except Http404:
                continue
            for item in in_range(series, values["start"], values["end"], overrides=series.overrides.all()):
                if series.canceled_at and item.starts_at > series.canceled_at:
                    continue
                results.append(event_data(series, actor, item, access=access, at=at, include_meeting=False))
        results.sort(key=lambda item: (item["starts_at"], item["id"], item["occurrence_id"]))
        return Response({"results": results})

    @transaction.atomic
    def post(self, request):
        creation_key = serializers.UUIDField().run_validation(request.data["creation_key"]) if "creation_key" in request.data else None
        if creation_key and (prior := Series.objects.filter(creation_key=creation_key).first()):
            return self.created_response(prior, request)
        form = SeriesInput(data=request.data, context={"actor": request.entity})
        form.is_valid(raise_exception=True)
        values = dict(form.validated_data)
        parent_id = values.pop("parent_id", None)
        host_as = values.pop("host_as", None)
        parent = get_object_or_404(Realm, pk=parent_id, type__in=HOST_TYPES) if parent_id else (
            Realm.objects.filter(entity=request.entity, type="page").first() if request.entity.type == "realm" else None)
        if values["access"] == Series.Access.ONLY_ME and parent and parent.type != "page":
            raise ValidationError({"access": "Only me is available for your own calendar."})
        mode, room_id = values.pop("conference", None), values.pop("conference_id", None)
        try:
            series = create_series(request.entity, values, parent, host_as=host_as)
        except IntegrityError:
            prior = Series.objects.filter(creation_key=creation_key).first() if creation_key else None
            if prior:
                return self.created_response(prior, request)
            raise
        configure_conference(series, request.entity, mode, room_id)
        set_announcement(series)
        return Response(event_data(series, request.entity, slot_data(series)), status=201)

    def created_response(self, series, request):
        if str(series.realm.created_by_id) != str(request.entity.pk):
            raise ValidationError({"creation_key": "This creation key is already in use."})
        if series.announcement_status == Series.Announcement.PENDING:
            enqueue_announcement(series.pk)
        return Response(event_data(series, request.entity, slot_data(series)))


class HostView(EventAPI):
    def get(self, request):
        actor = request.entity
        members = memberships(actor)
        eligible_communities = eligible_community_event_hosts(actor)
        options = active_realms(Realm.objects.filter(
            Q(pk__in=eligible_communities.values("realm_id"))
            | Q(pk__in=members.values("realm_id"), type="group", parent_id=None) | Q(entity=actor, type="page"),
        ))
        if term := request.query_params.get("q", "").strip()[:150]:
            options = options.filter(Q(name__icontains=term) | Q(slug__icontains=term))
        pager = EventPagination()
        page = pager.paginate_queryset(options.order_by("name", "pk"), request, view=self)
        modes_by_realm = {
            member.realm_id: [mode for mode in COMMUNITY_HOST_PERMISSIONS if getattr(member, f"host_as_{mode}")]
            for member in eligible_communities.filter(realm_id__in=[realm.pk for realm in page if realm.type == "community"])
        }
        response = pager.get_paginated_response([
            {"id": realm.pk, "name": realm.name, "type": realm.type, "profile": realm.profile, "entity_id": realm.entity_id,
             "is_verified": realm.is_verified,
             **({"host_as_options": modes_by_realm.get(realm.pk, [])} if realm.type == "community" else {})}
            for realm in page
        ])
        response.data["active_entity_id"] = actor.pk
        if any("self" in modes for modes in modes_by_realm.values()):
            account = getattr(actor, "users", None) if actor.type == "user" else None
            realm = getattr(actor, "realms", None) if actor.type == "realm" else None
            response.data["active_host_is_verified"] = bool(
                getattr(account, "is_badged", False) or getattr(realm, "is_verified", False)
            )
        return response


class TimeZoneView(EventAPI):
    def get(self, request):
        query = TimeZoneQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        venue = {"place": None, "pin_latitude": values.get("latitude"), "pin_longitude": values.get("longitude")}
        return Response({"time_zone": zone_for(venue, None, values.get("device_time_zone")).key})


class SeriesView(EventAPI):
    def get(self, request, event_id):
        series = self.series(request, event_id)
        if request.query_params.get("edit") == "1":
            require_management(series, request.entity)
            return Response(series_edit_data(series, request.entity))
        return Response(event_data(series, request.entity, slot_data(series)))

    @transaction.atomic
    def patch(self, request, event_id):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        if series.canceled_at:
            raise ValidationError("This event has been canceled.")
        form = SeriesInput(series, data=request.data, partial=True, context={"actor": request.entity})
        form.is_valid(raise_exception=True)
        values = dict(form.validated_data)
        mode, room_id = values.pop("conference", None), values.pop("conference_id", None)
        conference_before = conference_data(series) if mode else None
        new_access = values.get("access", series.access)
        if new_access == Series.Access.ONLY_ME and series.realm.parent and series.realm.parent.type != "page":
            raise ValidationError({"access": "Only me is available for your own calendar."})
        if new_access == Series.Access.ONLY_ME:
            Member.objects.filter(realm_id=series.pk).exclude(entity=series.realm.created_by).delete()
            Invite.objects.filter(realm_id=series.pk, status="pending").update(status="revoked", resolved_at=timezone.now())
        if "access" in values or "title" in values:
            series.realm.is_private = new_access != Series.Access.PUBLIC
            series.realm.name = values.get("title", series.title)[:150]
            series.realm.save(update_fields=["is_private", "name"])
        changed = any(getattr(series, field) != value for field, value in values.items())
        for field, value in values.items():
            setattr(series, field, value)
        if {"starts_at", "ends_at", "time_zone", "repeat_frequency", "repeat_weekdays"} & values.keys():
            reminder_pointer(series, timezone.now())
        if changed:
            series.save()
        configure_conference(series, request.entity, mode, room_id)
        if not changed and mode and conference_data(series) != conference_before:
            changed = True
            series.save(update_fields=["updated_at"])
        if ({"access", "announcement_audience"} & values.keys()
                and (not series.realm.parent or series.realm.parent.type != "group")):
            set_announcement(series)
        if changed:
            refresh_group_announcement(series)
            queue_activity(series.pk, UPDATED, f"{series.pk}:{series.updated_at.isoformat()}", request.entity.pk)
        return Response(event_data(series, request.entity, slot_data(series)))

    @transaction.atomic
    def delete(self, request, event_id):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        if not series.canceled_at:
            series.canceled_at = timezone.now()
            reminder_pointer(series, series.canceled_at)
            series.save(update_fields=["canceled_at", "next_reminder_at", "next_reminder_slot", "updated_at"])
            refresh_group_announcement(series)
            queue_activity(series.pk, UPDATED, f"{series.pk}:{series.updated_at.isoformat()}", request.entity.pk)
        return Response(event_data(series, request.entity, slot_data(series)))


def parse_slot(value):
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise Http404("Occurrence unavailable.") from exc


class OccurrenceView(EventAPI):
    def get(self, request, event_id, slot):
        series = self.series(request, event_id)
        return Response(event_data(series, request.entity, slot_data(series, parse_slot(slot))))

    @transaction.atomic
    def patch(self, request, event_id, slot):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        if series.canceled_at or series.repeat_frequency == "none":
            raise ValidationError("Only dates on an active recurring event can be edited here.")
        day = parse_slot(slot)
        existing = series.overrides.select_related("place_override", "map_item_override").filter(original_local_date=day).first()
        if not existing and not is_slot(series, day):
            raise Http404("Occurrence unavailable.")
        form = OccurrenceInput(data=request.data)
        form.is_valid(raise_exception=True)
        values = form.validated_data
        if not values:
            raise ValidationError("Provide an occurrence change.")
        override = existing or OccurrenceOverride(series=series, original_local_date=day)
        current = occurrence_for(series, day, existing)
        previous_fields = occurrence_fields(series, current)
        for field in ("title", "description"):
            if field in values:
                setattr(override, f"{field}_override", values[field])
        if "canceled" in values:
            override.canceled_at = timezone.now() if values["canceled"] else None
        if "venue" in values:
            venue_input = values["venue"]
            if venue_input is not None and venue_input.keys() == {"instructions"}:
                override.venue_instructions_override = venue_input["instructions"]
            else:
                override.override_venue = True
                venue = venue_from_input(venue_input, request.entity)
                for field, value in venue.items():
                    setattr(override, f"{field}_override", value)
                override.time_zone_override = zone_for(venue, series.meeting_format, series.time_zone).key
        if "starts_local" in values or "ends_local" in values:
            zone = zone_for({"place": None, "pin_latitude": None, "pin_longitude": None}, None,
                override.time_zone_override or series.time_zone)
            override.starts_at_override, override.ends_at_override = absolute_range(
                values.get("starts_local", current.starts_at), values.get("ends_local", current.ends_at), zone)
        override.save()
        updated = occurrence_for(series, day, override)
        if {"starts_local", "ends_local", "canceled"} & values.keys():
            reminder_pointer(series, timezone.now())
            series.save(update_fields=["next_reminder_at", "next_reminder_slot"])
        if previous_fields != occurrence_fields(series, updated):
            series.save(update_fields=["updated_at"])
            refresh_group_announcement(series)
            queue_activity(series.pk, UPDATED, f"{series.pk}:{series.updated_at.isoformat()}", request.entity.pk,
                occurrence_id=day.isoformat())
        return Response(event_data(series, request.entity, updated))


def occurrence_fields(series, occurrence):
    override = occurrence.override
    title = override.title_override if override and override.title_override is not None else series.title
    description = override.description_override if override and override.description_override is not None else series.description
    return (title, description, occurrence.starts_at, occurrence.ends_at, occurrence.time_zone,
            occurrence.canceled, occurrence_venue(series, occurrence))


class ParticipationView(EventAPI):
    @transaction.atomic
    def post(self, request, event_id):
        actor = request.entity
        series = self.series(request, event_id, write=True)
        joined, _ = event_access(series, actor)
        action = request.data.get("action")
        if action == "leave":
            if str(actor.pk) == str(series.realm.created_by_id):
                raise ValidationError("The organizer cannot leave their own event.")
            memberships(actor).filter(realm_id=series.pk).delete()
            pending = Invite.objects.filter(realm_id=series.pk, kind="request", status="pending", target_entity=actor)
            request_ids = list(pending.values_list("pk", flat=True))
            if request_ids:
                pending.update(status="revoked", resolved_at=timezone.now())
                queue_request_settlement(series.pk, request_ids)
            return Response({"joined": False})
        if series.canceled_at or not next_occurrence(series, timezone.now(), overrides=series.overrides.all()):
            raise ValidationError("This event is no longer accepting attendees.")
        if action == "join" and series.access == Series.Access.PUBLIC:
            member, created = Member.objects.get_or_create(realm_id=series.pk, entity=actor,
                defaults={"added_by": actor, "date_joined": timezone.now()})
            if created:
                queue_activity(series.pk, MEMBER_JOINED, member.pk, actor.pk)
            return Response({"joined": True})
        if action == "request" and series.access == Series.Access.PRIVATE:
            if joined:
                return Response({"joined": True})
            invite, created = Invite.objects.get_or_create(realm_id=series.pk, kind="request", status="pending",
                target_entity=actor, defaults={"created_by": actor})
            if created:
                queue_activity(series.pk, JOIN_REQUEST, invite.pk, actor.pk)
            return Response(InviteSerializer(invite).data)
        raise PermissionDenied("This event uses a different join method.")


class EventInvitesView(EventAPI):
    def get(self, request, event_id):
        series = self.series(request, event_id)
        require_management(series, request.entity)
        choices = serializers.ChoiceField(choices=("invite", "request"))
        kind = choices.run_validation(request.query_params.get("kind", "invite"))
        invites = Invite.objects.filter(realm_id=series.pk, kind=kind)
        if state := request.query_params.get("status"):
            invites = invites.filter(status=state)
        if target_id := request.query_params.get("target_id"):
            invites = invites.filter(pk=target_id)
        pager = EventPagination()
        page = pager.paginate_queryset(invites.order_by("-created_at", "pk"), request, view=self)
        return pager.get_paginated_response(InviteSerializer(page, many=True).data)

    @transaction.atomic
    def post(self, request, event_id):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        if (series.access == Series.Access.ONLY_ME or series.canceled_at
                or not next_occurrence(series, timezone.now(), overrides=series.overrides.all())):
            raise PermissionDenied("This event does not accept invitations.")
        try:
            invite, created = create_invite(series.realm, request.entity, raw_target=request.data.get("target"),
                target_entity_id=request.data.get("target_entity_id"), purpose="join")
        except InviteError as exc:
            raise ValidationError(exc.message) from exc
        return Response(InviteSerializer(invite).data, status=201 if created else 200)


class InviteDecisionView(EventAPI):
    @transaction.atomic
    def patch(self, request, event_id, invite_id):
        series = self.series(request, event_id, write=True)
        if series.access == Series.Access.ONLY_ME or series.canceled_at:
            raise PermissionDenied("This invitation is unavailable.")
        invite = transition_invite(actor=request.entity, account=request.user, invite_id=invite_id,
            action=request.data.get("action"), realm_id=event_id, expected_status="pending")
        return Response(InviteSerializer(invite).data)


class EventMembersView(EventAPI):
    def get(self, request, event_id):
        series = self.series(request, event_id)
        if not has_active_permission(request.entity, Permission.REALM_MEMBER_VIEW, series.realm, fresh=True):
            raise PermissionDenied("You cannot view this event’s attendees.")
        members = Member.objects.filter(realm_id=series.pk, role__realm_id=series.pk).select_related(
            "role", "entity__users", "entity__realms", "entity__bots", "added_by__users", "added_by__realms", "added_by__bots",
        )
        if search := request.query_params.get("search", "").strip()[:150]:
            if search.startswith("@"):
                handle = search[1:]
                members = members.filter(Q(entity__users__username__icontains=handle)
                    | Q(entity__realms__slug__icontains=handle) | Q(entity__bots__handle__icontains=handle))
            else:
                members = members.filter(Q(entity__users__first_name__icontains=search)
                    | Q(entity__users__middle_name__icontains=search) | Q(entity__users__last_name__icontains=search)
                    | Q(entity__realms__name__icontains=search) | Q(entity__bots__name__icontains=search))
        pager = EventPagination()
        page = pager.paginate_queryset(members.order_by(F("date_joined").desc(nulls_last=True), "pk"), request, view=self)
        rows = RealmMemberSerializer(page, many=True).data
        _, manager = event_access(series, request.entity)
        for row, member in zip(rows, page):
            row["can_remove"] = manager and _removable_event_member(series, request.entity, member)
        return pager.get_paginated_response(rows)


class EventMemberView(EventAPI):
    @transaction.atomic
    def delete(self, request, event_id, member_id):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        member = Member.objects.select_for_update(of=("self",)).select_related("role").filter(
            pk=member_id, realm_id=series.pk, role__realm_id=series.pk,
        ).first()
        if member is not None:
            if not _removable_event_member(series, request.entity, member):
                raise PermissionDenied("You cannot remove this event member.")
            member.delete()
        return Response(status=204)


def _removable_event_member(series, actor, member):
    organizer = str(series.realm.created_by_id)
    actor_id, member_id = str(actor.pk), str(member.entity_id)
    return member_id not in (actor_id, organizer) and not (
        member.role.is_default and (member.role.code == "owner" or (
            member.role.code == "admin" and actor_id != organizer
        ))
    )


class EventNotificationsView(EventAPI):
    def get(self, request, event_id):
        series = self.series(request, event_id)
        require_management(series, request.entity)
        try:
            page = max(1, int(request.query_params.get("page", 1)))
            size = max(1, min(50, int(request.query_params.get("page_size", 20))))
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid notification pagination") from exc
        return Response(history_page(series, request, page, size))

    @transaction.atomic
    def post(self, request, event_id):
        series = self.series(request, event_id, write=True)
        require_management(series, request.entity)
        revision = request.data.get("activity_revision")
        ids = request.data.get("notification_ids", [])
        if type(revision) is not int or revision < 0:
            raise ValidationError("Invalid activity revision")
        if not isinstance(ids, list) or len(ids) > 1000 or any(not isinstance(value, str) or not 0 < len(value) <= 200 for value in ids):
            raise ValidationError("Invalid notification IDs")
        return Response({"status": True, "acknowledged": acknowledge_activity(series, request.entity, ids)})
