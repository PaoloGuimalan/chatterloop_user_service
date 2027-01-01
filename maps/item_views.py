from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .item_access import ItemAccess, authorize_write
from .item_serializers import (
    ItemCreateSerializer, ItemListSerializer, ItemReadSerializer, ItemScopeSerializer,
    ItemSourcesSerializer, ItemWriteSerializer, item_source, validate_priority_for_owner,
)
from .item_viewport import ItemViewportSerializer, MAX_VIEWPORT_ITEMS, MIN_ZOOM, items_in_viewport, point_key
from .models import Item
from .pin_icons import get_pin_icons
from .places import resolve_place


def one_bookmark_per_place(items, actor):
    owned = {item.place_id for item in items if item.place_id and str(item.entity_id) == str(actor.pk)}
    represented = set()
    for item in items:
        if item.place_id:
            if item.place_id in represented or (item.place_id in owned and str(item.entity_id) != str(actor.pk)):
                continue
            represented.add(item.place_id)
        yield item


class ItemPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 50


class ItemIdentifierConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This item ID is already in use."


class ItemAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get_access(self, request):
        actor = getattr(request, "entity", None)
        if actor is None:
            raise PermissionDenied("An active profile is required for Map Items.")
        return ItemAccess(actor)

    def serialize(self, items, access, *, many=False, icons=None):
        return ItemReadSerializer(
            items, many=many,
            context={"actor": access.actor, "icons": get_pin_icons() if icons is None else icons},
        ).data


class PinIconCatalogView(ItemAPIView):
    def get(self, request):
        return Response({"icons": [icon for icon in get_pin_icons().values() if icon["is_active"]]})


class ItemSourcesView(ItemAPIView):
    def get(self, request):
        access = self.get_access(request)
        query = ItemSourcesSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        members = access.joined_sources()
        if search := query.validated_data["q"]:
            members = members.filter(Q(realm__name__icontains=search) | Q(realm__slug__icontains=search))
        if query.validated_data.get("can_create") is True:
            members = members.filter(can_create=True)
        paginator = ItemPagination()
        page = paginator.paginate_queryset(members, request, view=self)
        response = paginator.get_paginated_response([
            {
                **item_source(member.realm.entity, realm=member.realm),
                "can_create": member.can_create,
                "can_save_private": member.realm.type == "community" and bool(
                    member.role and member.role.is_default and member.role.code in ("owner", "admin")
                ),
            }
            for member in page
        ])
        response.data["personal"] = {**item_source(access.actor), "can_create": access.can_save_to_active_map()}
        response.data["min_zoom"] = MIN_ZOOM
        response.data["viewport_limit"] = MAX_VIEWPORT_ITEMS
        return response


class ItemViewportView(ItemAPIView):
    def get(self, request):
        from .place_views import content_in_viewport

        access = self.get_access(request)
        scope = ItemScopeSerializer(data=request.query_params)
        viewport = ItemViewportSerializer(data=request.query_params)
        scope.is_valid(raise_exception=True)
        viewport.is_valid(raise_exception=True)
        owner = access.source(**scope.validated_data) if scope.validated_data else None
        bounds = viewport.validated_data
        items = access.visible_items().filter(entity=owner) if owner else access.feed()
        main_priority = Q(entity=access.actor, entity__type="user", priority=Item.Priority.MAIN)
        always_visible = Q(entity=access.actor) | Q(
            priority__in=(Item.Priority.MAIN, Item.Priority.HIGH),
        )
        regular = items.exclude(main_priority)
        main_items = list(items.filter(main_priority).order_by("id"))
        always_visible_items = list(items_in_viewport(regular.filter(always_visible), bounds).order_by("id"))
        other_items = []
        if bounds["include_other_items"]:
            other_items = list(
                items_in_viewport(regular.exclude(always_visible), bounds).order_by("id")[:MAX_VIEWPORT_ITEMS + 1]
            )
        rows = main_items + always_visible_items + other_items[:MAX_VIEWPORT_ITEMS]
        content = content_in_viewport(access, bounds, rows, owner=owner)
        if request.query_params.get("include_events") == "true":
            from event.feature import enabled as events_enabled
            from event.map_feed import event_pins

            pins = event_pins(access.actor, bounds, owner=owner, main_bookmarks=main_items,
                blocked=access.blocked) if events_enabled() else []
            content["event_pins"] = pins
            if pins:
                covered_places = {pin["place_id"] for pin in pins if pin["place_id"]}
                covered_points = {point_key(pin["latitude"], pin["longitude"]) for pin in pins}
                covered_items = {item_id for pin in pins for item_id in pin.pop("map_item_ids", ())}
                content["places"] = [place for place in content["places"]
                    if str(place["place_id"]) not in covered_places
                    and point_key(place["latitude"], place["longitude"]) not in covered_points]
                rows = [item for item in rows if str(item.pk) not in covered_items and str(item.place_id) not in covered_places
                    and point_key(item.latitude, item.longitude) not in covered_points]
        if owner is None:
            rows = list(one_bookmark_per_place(rows, access.actor))
        return Response({
            "source": item_source(owner) if owner else None,
            "items": self.serialize(rows, access, many=True) if rows else [],
            "truncated": len(other_items) > MAX_VIEWPORT_ITEMS,
            **content,
        })


class ItemListView(ItemAPIView):
    def get(self, request):
        access = self.get_access(request)
        query = ItemListSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        filters = query.validated_data
        source = {key: filters[key] for key in ("entity_id", "handle") if key in filters}
        owner = access.source(**source) if source else None
        items = access.visible_items()
        if owner:
            items = items.filter(entity=owner)
        elif filters.get("scope") == "shared":
            items = items.filter(audience=Item.Audience.CONNECTIONS).exclude(entity=access.actor)
        else:
            items = items.filter(entity=access.actor)
        if search := filters.get("q"):
            items = items.filter(
                Q(name__icontains=search) | Q(description__icontains=search) | Q(address__icontains=search),
            )
        paginator = ItemPagination()
        page = paginator.paginate_queryset(items.order_by("-created_at", "id"), request, view=self)
        return paginator.get_paginated_response(self.serialize(page, access, many=True))

    @transaction.atomic
    def post(self, request):
        access = self.get_access(request)
        icons = get_pin_icons()
        serializer = ItemCreateSerializer(data=request.data, context={"icons": icons})
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        item_id = values.pop("id", None)
        target_id = values.pop("entity_id", None)
        owner = access.source(entity_id=target_id) if target_id else access.actor
        authorize_write(
            request, access.actor, owner, values.get("audience", Item.Audience.PRIVATE), creating=True,
        )
        validate_priority_for_owner(owner, values.get("priority"))
        place = resolve_place(place_id=values.pop("place_id", None), place_token=values.pop("place_token", None), lock=True)
        if place:
            values.update(place_id=place.pk, latitude=place.latitude, longitude=place.longitude)
            values.setdefault("name", place.name[:120])
            values.setdefault("address", place.address)
        created = True
        try:
            with transaction.atomic():
                if item_id is None:
                    item = Item.objects.create(entity=owner, **values)
                else:
                    item, created = Item.objects.get_or_create(id=item_id, entity=owner, defaults=values)
        except IntegrityError:
            existing = Item.objects.filter(entity=owner, place=place).first() if place else None
            if existing:
                raise ItemIdentifierConflict({"detail": "This place is already saved.", "item_id": str(existing.pk)}) from None
            if item_id and Item.objects.filter(pk=item_id).exists():
                raise ItemIdentifierConflict() from None
            raise
        if not created and any(getattr(item, field) != value for field, value in values.items()):
            raise ItemIdentifierConflict()
        result = access.visible_items().get(pk=item.pk)
        return Response(self.serialize(result, access, icons=icons),
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class ItemDetailView(ItemAPIView):
    def get(self, request, item_id):
        access = self.get_access(request)
        item = get_object_or_404(access.visible_items(), pk=item_id)
        return Response(self.serialize(item, access))

    @transaction.atomic
    def patch(self, request, item_id):
        access = self.get_access(request)
        visible = get_object_or_404(access.visible_items(), pk=item_id)
        icons = get_pin_icons()
        # Authorize the scope before locking the item, matching the lock order
        # used by other community mutations. Ownership cannot change on edit.
        authorize_write(request, access.actor, visible.entity, visible.audience, creating=False)
        item = get_object_or_404(Item.objects.select_for_update(), pk=item_id)
        serializer = ItemWriteSerializer(item, data=request.data, partial=True, context={"icons": icons})
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        validate_priority_for_owner(visible.entity, values.get("priority"))
        if values.get("audience", item.audience) != item.audience:
            authorize_write(request, access.actor, visible.entity, values["audience"], creating=False)
        for field, value in values.items():
            setattr(item, field, value)
        if values:
            item.save(update_fields=[*values, "updated_at"])
        return Response(self.serialize(access.visible_items().get(pk=item.pk), access, icons=icons))

    @transaction.atomic
    def delete(self, request, item_id):
        access = self.get_access(request)
        visible = get_object_or_404(access.visible_items(), pk=item_id)
        authorize_write(request, access.actor, visible.entity, visible.audience, creating=False)
        item = get_object_or_404(Item.objects.select_for_update(), pk=item_id)
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
