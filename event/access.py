from django.db.models import Case, Exists, F, OuterRef, Q, Value, When
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from community.access import active_realms, effective_realm_access
from community.models import Invite, Member, Realm
from entity.models import Connection, EntityPermission, Follow, PermissionCatalogEntry, RolePermission
from entity.permissions import Permission
from entity.services.blocking import get_blocked_account_ids
from event.models import Series


HOST_TYPES = ("community", "page", "group")
COMMUNITY_HOST_PERMISSIONS = {
    "community": Permission.REALM_EVENT_CREATE,
    "self": Permission.REALM_EVENT_CREATE_SELF,
}


def memberships(actor):
    return Member.objects.filter(entity=actor, role__realm_id=F("realm_id"))


def _attendee_profiles(actor):
    if actor is None:
        return None
    if actor.type == "user":
        from user.models import Account
        return Account.objects.filter(entity=actor, is_active=True)
    if actor.type == "realm":
        return active_realms(Realm.objects.filter(entity=actor, type="page"))
    return None


def actor_can_attend(actor):
    profiles = _attendee_profiles(actor)
    return profiles is not None and profiles.exists()


def _host_open_to(parent, actor):
    return parent is None or (parent.type == "page" and (
        not parent.is_private or str(parent.entity_id) == str(actor.pk)
    ))


def host_scope(parent, actor):
    if _host_open_to(parent, actor):
        return True
    if parent.type == "page" and Follow.objects.filter(follower=actor, followee=parent.entity, status=True).exists():
        return True
    return memberships(actor).filter(realm=parent).exists()


def eligible_community_event_hosts(actor):
    owner = Q(role__is_default=True, role__code="owner")
    options = {}
    for mode, permission in COMMUNITY_HOST_PERMISSIONS.items():
        active = PermissionCatalogEntry.objects.filter(
            code=permission, scope="realm", is_active=True, realm_types__code="community",
        )
        overrides = EntityPermission.objects.filter(
            entity=actor, realm_id=OuterRef("realm_id"), permission__code=permission,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        role_grant = RolePermission.objects.filter(role_id=OuterRef("role_id"), permission__code=permission)
        allowed = Exists(active) & (
            owner | (~Exists(overrides.filter(effect="deny")) & (
                Exists(overrides.filter(effect="grant")) | Exists(role_grant)
            ))
        )
        options[f"host_as_{mode}"] = Case(When(allowed, then=Value(True)), default=Value(False))
    return memberships(actor).filter(realm__type="community").annotate(**options).filter(
        Q(host_as_community=True) | Q(host_as_self=True),
    )


def resolve_event_host(actor, parent, host_as=None):
    denied = "You cannot create an event for this host."
    if not actor_can_attend(actor):
        raise PermissionDenied(denied)
    if parent and (parent.type not in HOST_TYPES or not effective_realm_access(parent).allowed):
        raise PermissionDenied(denied)
    if parent and parent.type == "community":
        membership = eligible_community_event_hosts(actor).filter(realm=parent).first()
        allowed = [mode for mode in COMMUNITY_HOST_PERMISSIONS if membership and getattr(membership, f"host_as_{mode}")]
        # Older clients leave this empty. Keep the existing community default
        # when both are available, and auto-select a sole grant.
        mode = host_as or (allowed[0] if allowed else None)
        if mode not in allowed:
            raise PermissionDenied(denied)
        return actor if mode == "self" else parent.entity

    if host_as is not None:
        raise ValidationError({"host_as": "Choose a hosting identity only for a community event."})
    if not parent and actor.type == "user":
        return actor
    if parent and parent.type == "page" and parent.entity_id == actor.pk:
        return actor
    if parent and parent.type == "group" and parent.parent_id is None and memberships(actor).filter(realm=parent).exists():
        return actor
    raise PermissionDenied(denied)


def _manager_memberships(actor):
    return memberships(actor).filter(role__is_default=True, role__code__in=("owner", "admin"))


def can_manage(series, actor):
    if not host_scope(series.realm.parent, actor):
        return False
    return str(series.realm.created_by_id) == str(actor.pk) or _manager_memberships(actor).filter(realm_id=series.pk).exists()


def check_host_access(series, actor):
    if not actor_can_attend(actor) or not effective_realm_access(series.realm).allowed:
        return False
    blocked = set(get_blocked_account_ids(actor))
    if {series.host_entity_id, series.realm.created_by_id} & blocked:
        return False
    if series.access == Series.Access.ONLY_ME:
        return str(series.realm.created_by_id) == str(actor.pk)
    return host_scope(series.realm.parent, actor)


def _requires_connection(series, joined, manager, targeted):
    return series.announcement_audience == "connections" and not (joined or manager or targeted)


def event_access(series, actor):
    if not check_host_access(series, actor):
        raise Http404("Event unavailable.")
    joined = memberships(actor).filter(realm_id=series.pk).exists()
    manager = can_manage(series, actor)
    targeted = Invite.objects.filter(realm_id=series.pk, target_entity=actor, kind="invite", status="pending").exists()
    if _requires_connection(series, joined, manager, targeted) and not Connection.objects.filter(
        Q(action_by=actor, involved_entity_id=series.host_entity_id) |
        Q(involved_entity=actor, action_by_id=series.host_entity_id), status=True,
    ).exists():
        raise Http404("Event unavailable.")
    return joined, manager


def visible_series(actor):
    member = memberships(actor)
    connections = Connection.objects.filter(
        Q(action_by=actor, involved_entity_id=OuterRef("host_entity_id"))
        | Q(involved_entity=actor, action_by_id=OuterRef("host_entity_id")),
        status=True,
    )
    return (Series.objects.select_related("realm__parent", "host_entity", "place", "map_item")
        .filter(realm_id__in=active_realms(Realm.objects.filter(type="event")).values("pk"))
        .annotate(
            joined_event=Exists(member.filter(realm_id=OuterRef("realm_id"))),
            joined_host=Exists(member.filter(realm_id=OuterRef("realm__parent_id"))),
            invited_event=Exists(Invite.objects.filter(realm_id=OuterRef("realm_id"),
                target_entity=actor, kind="invite", status="pending")),
            connected_host=Exists(connections),
        ).filter(Q(realm__created_by=actor) | Q(host_entity=actor) | Q(joined_event=True)
                 | Q(joined_host=True) | Q(invited_event=True)
                 | Q(connected_host=True, announcement_audience__in=("public", "connections"))))


def visible_map_series(actor, blocked):
    profiles = _attendee_profiles(actor)
    if profiles is None:
        return Series.objects.none()
    return (visible_series(actor)
        .filter(Exists(profiles))
        .exclude(Q(host_entity_id__in=blocked) | Q(realm__created_by_id__in=blocked))
        .annotate(
            event_manager_role=Exists(_manager_memberships(actor).filter(realm_id=OuterRef("realm_id"))),
            follows_parent=Exists(Follow.objects.filter(
                follower=actor, followee_id=OuterRef("realm__parent__entity_id"), status=True,
            )),
        ))


def map_event_access(series, actor):
    """Apply the remaining access rules to a row from visible_map_series."""
    parent = series.realm.parent
    in_host_scope = (_host_open_to(parent, actor) or series.joined_host
                     or (parent.type == "page" and series.follows_parent))
    creator = str(series.realm.created_by_id) == str(actor.pk)
    if series.access == Series.Access.ONLY_ME:
        if not creator:
            return None
    elif not in_host_scope:
        return None

    joined = series.joined_event
    manager = in_host_scope and (creator or series.event_manager_role)
    if _requires_connection(series, joined, manager, series.invited_event) and not series.connected_host:
        return None
    return joined, manager


def require_management(series, actor):
    _, manager = event_access(series, actor)
    if not manager:
        raise PermissionDenied("You cannot manage this event.")
