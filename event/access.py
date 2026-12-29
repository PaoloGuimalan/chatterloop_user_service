from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from rest_framework.exceptions import PermissionDenied

from community.access import active_realms, effective_realm_access
from community.models import Invite, Member, Realm
from entity.models import Block, Connection, Follow
from entity.permissions import Permission
from entity.services.blocking import get_blocked_account_ids
from entity.services.permission_resolver import has_active_permission
from event.models import Series


HOST_TYPES = ("community", "page", "group")


def memberships(actor):
    return Member.objects.filter(entity=actor, role__realm_id=F("realm_id"))


def actor_can_attend(actor):
    if actor is None:
        return False
    if actor.type == "user":
        from user.models import Account
        return Account.objects.filter(entity=actor, is_active=True).exists()
    return actor.type == "realm" and active_realms(Realm.objects.filter(entity=actor, type="page")).exists()


def host_scope(parent, actor):
    if parent is None:
        return True
    if parent.type == "page" and not parent.is_private:
        return True
    if parent.type == "page" and str(parent.entity_id) == str(actor.pk):
        return True
    if parent.type == "page" and Follow.objects.filter(follower=actor, followee=parent.entity, status=True).exists():
        return True
    return memberships(actor).filter(realm=parent).exists()


def can_create_for(actor, parent):
    if not actor_can_attend(actor):
        return False
    if parent is None:
        return actor.type == "user"
    if parent.type not in HOST_TYPES or not effective_realm_access(parent).allowed:
        return False
    if parent.type == "page":
        return str(parent.entity_id) == str(actor.pk)
    if parent.type == "group":
        return parent.parent_id is None and memberships(actor).filter(realm=parent).exists()
    return has_active_permission(actor, Permission.REALM_EVENT_CREATE, parent, fresh=True)


def can_manage(series, actor):
    if not host_scope(series.realm.parent, actor):
        return False
    return str(series.realm.created_by_id) == str(actor.pk) or memberships(actor).filter(
        realm_id=series.pk, role__is_default=True, role__code__in=("owner", "admin"),
    ).exists()


def check_host_access(series, actor):
    if not actor_can_attend(actor) or not effective_realm_access(series.realm).allowed:
        return False
    blocked = set(get_blocked_account_ids(actor))
    if {series.host_entity_id, series.realm.created_by_id} & blocked:
        return False
    if series.access == Series.Access.ONLY_ME:
        return str(series.realm.created_by_id) == str(actor.pk)
    return host_scope(series.realm.parent, actor)


def event_access(series, actor):
    if not check_host_access(series, actor):
        raise Http404("Event unavailable.")
    joined = memberships(actor).filter(realm_id=series.pk).exists()
    manager = can_manage(series, actor)
    targeted = Invite.objects.filter(realm_id=series.pk, target_entity=actor, kind="invite", status="pending").exists()
    if not (joined or manager or targeted):
        if series.announcement_audience == "connections":
            if not Connection.objects.filter(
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
    return (Series.objects.select_related("realm__parent", "host_entity", "place")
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


def require_management(series, actor):
    _, manager = event_access(series, actor)
    if not manager:
        raise PermissionDenied("You cannot manage this event.")


def reminder_recipients(series):
    """Get eligible current attendees in one query, including identity and host access."""
    host = series.realm.parent
    restricted = (series.host_entity_id, series.realm.created_by_id)
    blocking = Block.objects.filter(
        Q(blocker_id=OuterRef("entity_id"), blocked_id__in=restricted)
        | Q(blocked_id=OuterRef("entity_id"), blocker_id__in=restricted))
    rows = Member.objects.filter(realm_id=series.pk, role__realm_id=F("realm_id")).filter(
        Q(entity__type="user", entity__users__is_active=True)
        | Q(entity__type="realm", entity__realms__in=active_realms(Realm.objects.filter(type="page"))),
        ~Exists(blocking),
    )
    if series.access == Series.Access.ONLY_ME:
        return rows.filter(entity_id=series.realm.created_by_id).values_list("entity_id", flat=True)
    if host and (host.type != "page" or host.is_private):
        parent_member = Member.objects.filter(realm=host, entity_id=OuterRef("entity_id"), role__realm_id=F("realm_id"))
        admitted = Q(Exists(parent_member))
        if host.type == "page":
            follower = Follow.objects.filter(follower_id=OuterRef("entity_id"), followee_id=host.entity_id, status=True)
            admitted |= Q(entity_id=host.entity_id) | Q(Exists(follower))
        rows = rows.filter(admitted)
    return rows.values_list("entity_id", flat=True)
