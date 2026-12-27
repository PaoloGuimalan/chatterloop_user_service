from django.db import transaction
from django.db.models import Case, CharField, Count, F, When, Window
from django.db.models.functions import RowNumber
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.response import Response

from entity.utils import entity_side_is_visible
from newsfeed.models import Post, PostKind
from newsfeed.serializers import PostSerializer
from newsfeed.services.post_cards import read_only_post_cards
from newsfeed.services.post_kinds import live_kinds_filter
from newsfeed.services.post_visibility import visible_posts_filter

from .item_views import ItemAPIView, ItemPagination
from .item_serializers import ItemScopeSerializer, item_source
from .item_viewport import MAX_VIEWPORT_ITEMS, items_in_viewport
from .models import Item, Place
from .place_display import visible_place_types
from .pin_icons import get_pin_icons
from .places import personal_bookmarks_by_place, place_data, post_map_info, resolve_place
from .serializers import PlaceSelectionSerializer


_MAP_CONTENT_KINDS = (PostKind.FEED, PostKind.MOMENT)


def public_map_posts(blocked_ids):
    return Post.objects.filter(
        visible_posts_filter(None), live_kinds_filter(_MAP_CONTENT_KINDS), entity_side_is_visible("entity"),
        privacy_status="public", approval=1, deleted_at=None, is_archived=False,
    ).exclude(entity_id__in=blocked_ids)


def visible_connection_bookmarks(access, place_ids):
    return (
        access.visible_items()
        .filter(place_id__in=place_ids, audience=Item.Audience.CONNECTIONS)
        .exclude(entity_id=access.actor.pk)
    )


def visible_realm_bookmarks(access, place_ids, owner):
    if owner and owner.type == "realm":
        return access.visible_items().filter(place_id__in=place_ids, entity=owner, entity__realms__type="community")
    return access.feed().filter(place_id__in=place_ids, entity__realms__type="community")


def bookmark_previews(query, *order):
    return list(
        query
        .annotate(
            place_bookmark_count=Window(Count("pk"), partition_by=F("place_id")),
            place_bookmark_row=Window(
                RowNumber(), partition_by=F("place_id"), order_by=order,
            ),
        )
        .filter(place_bookmark_row__lte=3)
        .order_by("place_id", "place_bookmark_row")
    )


def bookmark_summaries(previews):
    summaries = {}
    for bookmark in previews:
        summary = summaries.setdefault(bookmark.place_id, {"count": bookmark.place_bookmark_count, "people": []})
        summary["people"].append(item_source(bookmark.entity))
    return summaries


def places_with_bookmarks(access, places, owner):
    if not places:
        return []
    ids = [place.pk for place in places]
    connections = bookmark_summaries(bookmark_previews(
        visible_connection_bookmarks(access, ids), F("created_at").desc(), F("pk").asc(),
    ))
    realm_rows = bookmark_previews(
        visible_realm_bookmarks(access, ids, owner),
        F("use_custom_place_icon").desc(), F("created_at").desc(), F("pk").asc(),
    )
    realms = bookmark_summaries(realm_rows)
    realm_icons = {}
    for item in realm_rows:
        if item.use_custom_place_icon:
            realm_icons.setdefault(item.place_id, item.icon_key)
    personal = personal_bookmarks_by_place(access.actor, ids)
    icons = get_pin_icons() if realm_icons or any(personal.values()) else {}
    return [
        {
            **place_data(place),
            "connection_bookmarks": connections.get(place.pk),
            "realm_bookmarks": realms.get(place.pk),
            "is_saved_by_viewer": place.pk in personal,
            "personal_bookmark_icon": icons.get(personal.get(place.pk)),
            "realm_bookmark_icon": icons.get(realm_icons.get(place.pk)),
        }
        for place in places
    ]


def scope_owner(request, access):
    query = ItemScopeSerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    return access.source(**query.validated_data) if query.validated_data else None


def content_in_viewport(access, bounds, items, *, owner):
    include_catalog = owner is None
    bookmarked_places = {item.place_id: item.place for item in items if item.place_id}
    catalog = []
    if include_catalog:
        allowed = visible_place_types(bounds["zoom"])
        public_places = Place.objects.filter(type__in=allowed).exclude(pk__in=bookmarked_places)
        catalog = list(items_in_viewport(public_places, bounds).order_by("pk")[:MAX_VIEWPORT_ITEMS + 1])

    places = [*bookmarked_places.values(), *catalog[:MAX_VIEWPORT_ITEMS]]
    pins = []
    if include_catalog and bounds["include_other_items"]:
        posts = public_map_posts(access.blocked)
        pins = list(items_in_viewport(posts.filter(map_latitude__isnull=False).alias(
            latitude=F("map_latitude"), longitude=F("map_longitude"),
        ), bounds).order_by("-date_posted", "-pk").values(
            "post_id", "on_feed", latitude=F("map_latitude"), longitude=F("map_longitude"),
            moment_author_id=Case(When(on_feed=PostKind.MOMENT, is_anonymous=False, then=F("entity_id")), output_field=CharField()),
        )[:MAX_VIEWPORT_ITEMS + 1])
    return {
        "places": places_with_bookmarks(access, places, owner),
        "content_pins": pins[:MAX_VIEWPORT_ITEMS],
        "content_truncated": len(catalog) > MAX_VIEWPORT_ITEMS or len(pins) > MAX_VIEWPORT_ITEMS,
    }


class PlaceDetailView(ItemAPIView):
    def get(self, request, place_id):
        access = self.get_access(request)
        owner = scope_owner(request, access)
        place = get_object_or_404(Place, pk=place_id)
        count = public_map_posts(access.blocked).filter(map_place=place).count()
        details, = places_with_bookmarks(access, [place], owner)
        return Response({**details, "post_count": count})


class PlaceConnectionBookmarksView(ItemAPIView):
    def get(self, request, place_id):
        access = self.get_access(request)
        get_object_or_404(Place.objects.only("pk"), pk=place_id)
        source = request.query_params.get("source", "connections")
        if source == "realms":
            bookmarks = visible_realm_bookmarks(access, [place_id], scope_owner(request, access)).order_by(
                "-use_custom_place_icon", "-created_at", "pk",
            )
        elif source == "connections":
            bookmarks = visible_connection_bookmarks(access, [place_id]).order_by("-created_at", "pk")
        else:
            raise serializers.ValidationError({"source": "Choose connections or realms."})
        paginator = ItemPagination()
        page = paginator.paginate_queryset(bookmarks, request, view=self)
        return paginator.get_paginated_response([item_source(bookmark.entity) for bookmark in page])


class RouteDestinationSerializer(serializers.Serializer):
    place_token = serializers.CharField(max_length=4096)

    def validate(self, attrs):
        if extra := set(self.initial_data) - {"place_token"}:
            raise serializers.ValidationError({key: "This field cannot be set." for key in extra})
        return attrs


class RouteDestinationView(ItemAPIView):
    def post(self, request):
        self.get_access(request)
        serializer = RouteDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        place = resolve_place(place_token=serializer.validated_data["place_token"])
        return Response(place_data(place))


class PlacePostsView(ItemAPIView):
    def get(self, request, place_id):
        access = self.get_access(request)
        place = get_object_or_404(Place, pk=place_id)
        posts = read_only_post_cards(public_map_posts(access.blocked).filter(map_place=place)).order_by("-date_posted", "-pk")
        paginator = ItemPagination()
        page = paginator.paginate_queryset(posts, request, view=self)
        return paginator.get_paginated_response(PostSerializer(
            page, many=True, context={"request": request, "suppress_link_previews": True},
        ).data)


class PostLocationSerializer(PlaceSelectionSerializer):
    item_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        coordinate_fields = {"latitude", "longitude"}.intersection(attrs)
        selector_count = len({"place_id", "place_token", "item_id"}.intersection(attrs)) + bool(coordinate_fields)
        if selector_count != 1 or (coordinate_fields and len(coordinate_fields) != 2):
            raise serializers.ValidationError("Choose a searched place, saved map item, or coordinate pair.")
        extra = set(self.initial_data) - self.fields.keys()
        if extra:
            raise serializers.ValidationError({key: "This field cannot be set." for key in extra})
        return attrs


class PostLocationView(ItemAPIView):
    def owned_post(self, actor, post_id, *, live=False):
        posts = Post.objects.select_for_update().filter(
            pk=post_id, entity=actor, deleted_at=None, on_feed__in=_MAP_CONTENT_KINDS,
        )
        if live:
            posts = posts.filter(live_kinds_filter(_MAP_CONTENT_KINDS), is_archived=False)
        return get_object_or_404(posts)

    @transaction.atomic
    def put(self, request, post_id):
        access = self.get_access(request)
        post = self.owned_post(access.actor, post_id, live=True)
        serializer = PostLocationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        place = None
        latitude, longitude = values.get("latitude"), values.get("longitude")
        if "item_id" in values:
            item = get_object_or_404(access.visible_items(), pk=values["item_id"])
            if item.place_id:
                place = item.place
            else:
                latitude, longitude = item.latitude, item.longitude
        else:
            place = resolve_place(place_id=values.get("place_id"), place_token=values.get("place_token"))
        Post.objects.filter(pk=post.pk).update(map_place=place, map_latitude=latitude, map_longitude=longitude)
        post.map_place, post.map_latitude, post.map_longitude = place, latitude, longitude
        return Response(post_map_info(post))

    @transaction.atomic
    def delete(self, request, post_id):
        access = self.get_access(request)
        post = self.owned_post(access.actor, post_id)
        Post.objects.filter(pk=post.pk).update(map_place=None, map_latitude=None, map_longitude=None)
        return Response(status=status.HTTP_204_NO_CONTENT)
