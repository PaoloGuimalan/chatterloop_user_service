"""Visibility and write scopes shared by all map item endpoints."""

from django.db.models import BooleanField, Case, Exists, F, OuterRef, Q, When
from django.http import Http404
from django.utils.timezone import now
from rest_framework.exceptions import PermissionDenied, ValidationError

from community.access import active_realms, lock_realm_mutation
from community.models import Member, Realm
from community.role_policy import require_realm_actor, role_management_actor
from entity.models import Connection, Entity, EntityPermission, PermissionCatalogEntry, RolePermission
from entity.permissions import Permission
from entity.services.blocking import get_blocked_account_ids
from entity.services.permission_resolver import has_active_permission

from .models import Item


_MANAGERS = ("owner", "admin")
_MAP_REALM_TYPES = ("community",)
_SOURCE_RELATIONS = ("users", "realms")
_CREATE = Permission.REALM_MAP_ITEM_CREATE


class ItemAccess:
    def __init__(self, actor):
        self.actor = actor
        self.blocked = get_blocked_account_ids(actor)
        self.realms = active_realms(
            Realm.objects.filter(type__in=_MAP_REALM_TYPES).exclude(entity_id__in=self.blocked)
        )

    def memberships(self):
        return Member.objects.filter(
            entity=self.actor, realm__in=self.realms, role__realm_id=F("realm_id"),
        )

    def visible_items(self):
        memberships = self.memberships().filter(realm__entity_id=OuterRef("entity_id"))
        managers = memberships.filter(role__is_default=True, role__code__in=_MANAGERS)
        connections = Connection.objects.filter(
            Q(action_by=self.actor, involved_entity_id=OuterRef("entity_id"))
            | Q(involved_entity=self.actor, action_by_id=OuterRef("entity_id")),
            status=True,
        )
        personal = Q(entity__type="user", entity_id=self.actor.pk)
        shared = Q(
            entity__type="user", entity__users__is_active=True, entity__users__is_verified=True,
            audience=Item.Audience.CONNECTIONS, accepted_connection=True,
        )
        realm = Q(entity__type="realm", entity__realms__in=self.realms) & (
            (Q(entity_id=self.actor.pk) & ~Q(entity__realms__type="community"))
            | Q(realm_manager=True)
            | Q(audience=Item.Audience.MEMBERS, realm_member=True)
        )
        return (
            Item.objects.exclude(entity_id__in=self.blocked)
            .alias(accepted_connection=Exists(connections), realm_member=Exists(memberships))
            .annotate(realm_manager=Exists(managers))
            .filter(personal | shared | realm)
            .select_related("entity__users", "entity__realms", "place")
        )

    def feed(self):
        return self.visible_items().filter(
            Q(entity_id=self.actor.pk)
            | Q(entity__type="user", audience=Item.Audience.CONNECTIONS)
            | Q(entity__type="realm", audience=Item.Audience.MEMBERS),
        )

    def source(self, *, entity_id=None, handle=None):
        """Resolve a profile route and authorize opening its map, even if empty."""
        entities = Entity.objects.select_related(*_SOURCE_RELATIONS).filter(
            Q(type="user") | Q(type="realm", realms__in=self.realms),
        )
        if handle is not None:
            owner = entities.filter(type="user", users__username=handle).first()
            if owner is None:
                owner = entities.filter(Q(realms__slug=handle) | Q(realms__realm_id=handle), type="realm").first()
        else:
            owner = entities.filter(pk=entity_id).first()
        if owner is None or owner.pk in self.blocked:
            raise Http404
        if owner.type == "user":
            account = getattr(owner, "users", None)
            if account is None or not account.is_active or (owner.pk != str(self.actor.pk) and not account.is_verified):
                raise Http404
            return owner
        realm = owner.realms
        own_realm = owner.pk == str(self.actor.pk) and realm.type != "community"
        if not own_realm and not self.memberships().filter(realm_id=realm.pk).exists():
            raise Http404
        return owner

    def joined_sources(self):
        """Source picker rows, with the same community grant precedence as writes."""
        permission = PermissionCatalogEntry.objects.filter(
            code=_CREATE, scope="realm", is_active=True, realm_types__code="community",
        )
        overrides = EntityPermission.objects.filter(
            entity=self.actor, realm_id=OuterRef("realm_id"), permission__code=_CREATE,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now()))
        role_grants = RolePermission.objects.filter(role_id=OuterRef("role_id"), permission__code=_CREATE)
        return (
            self.memberships().select_related("realm__entity", "role")
            .alias(
                create_active=Exists(permission),
                create_denied=Exists(overrides.filter(effect="deny")),
                create_granted=Exists(overrides.filter(effect="grant")),
                role_can_create=Exists(role_grants),
            )
            .annotate(can_create=Case(
                When(
                    Q(realm__type="community", create_active=True) & (
                        Q(role__is_default=True, role__code="owner")
                        | (Q(create_denied=False) & (Q(create_granted=True) | Q(role_can_create=True)))
                    ),
                    then=True,
                ),
                default=False, output_field=BooleanField(),
            ))
            .order_by("realm__name", "realm_id")
        )


def authorize_write(request, actor, owner, audience, *, creating):
    if owner.type == "user" and str(owner.pk) == str(actor.pk):
        if audience not in (Item.Audience.PRIVATE, Item.Audience.CONNECTIONS):
            raise ValidationError({"audience": "Personal places support Only me or Connections."})
        return

    realm = getattr(owner, "realms", None)
    if realm is None or realm.type != "community":
        raise PermissionDenied("You cannot save to this map.")
    realm = lock_realm_mutation(realm, actor)
    member_actor = role_management_actor(request, realm)
    tier = require_realm_actor(member_actor, realm)
    if creating and not has_active_permission(member_actor, _CREATE, realm, fresh=True):
        raise PermissionDenied("You cannot create items for this community.")
    if not creating and tier not in _MANAGERS:
        raise PermissionDenied("Only community owners and admins can manage these items.")
    if audience not in (Item.Audience.PRIVATE, Item.Audience.MEMBERS):
        raise ValidationError({"audience": "Community places support Private or Members."})
    if audience == Item.Audience.PRIVATE and tier not in _MANAGERS:
        raise ValidationError({"audience": "Only community owners and admins can save private items."})
