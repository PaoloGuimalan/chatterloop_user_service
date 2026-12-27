from importlib import import_module
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import resolve
from django.utils.timezone import now
from rest_framework.test import APIRequestFactory, force_authenticate

from bot.models import Bot
from community.models import Member, Realm
from core.models import Variable
from entity.models import Block, Connection, Entity, EntityPermission, PermissionCatalogEntry
from entity.permissions import Permission
from entity.roles import get_default_role
from newsfeed.models import Post, PostKind, PostTag
from user.models import Account

from .item_viewport import MAX_VIEWPORT_ITEMS
from .models import Item, Place


_VIEW = {"west": 120.97, "east": 121.00, "south": 14.57, "north": 14.61, "zoom": 17}
_PLACE = {"name": "Trail entrance", "latitude": 14.59, "longitude": 120.98}


class ItemAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for operation in ("_redis_get", "_redis_set", "_redis_delete"):
            cls.enterClassContext(patch(f"entity.services.permission_catalog_cache.{operation}", return_value=None))

    @staticmethod
    def person(handle):
        return Account.objects.create(
            entity=Entity.objects.create(type="user"), username=handle,
            email=f"{handle}@example.com", first_name=handle, last_name="Test", is_verified=True,
        )

    @staticmethod
    def realm(handle, created_by, *, kind="community", parent=None):
        return Realm.objects.create(
            entity=Entity.objects.create(type="realm"), type=kind, slug=handle,
            name=handle.replace("-", " ").title(), profile="https://example.com/avatar.png",
            created_by=created_by.entity, parent=parent,
        )

    @staticmethod
    def join(account, realm, role="member"):
        return Member.objects.create(
            entity=account.entity, realm=realm, role=get_default_role(role, realm=realm),
            added_by=realm.created_by,
        )

    @classmethod
    def setUpTestData(cls):
        cls.owner = cls.person("mapowner")
        cls.admin = cls.person("mapadmin")
        cls.member = cls.person("mapmember")
        cls.outsider = cls.person("mapoutsider")
        cls.friend = cls.person("mapfriend")
        cls.community = cls.realm("manila-riders", cls.owner)
        cls.join(cls.owner, cls.community, "owner")
        cls.join(cls.admin, cls.community, "admin")
        cls.membership = cls.join(cls.member, cls.community)
        cls.page = cls.realm("map-page", cls.owner, kind="page")
        cls.join(cls.admin, cls.page, "admin")
        cls.permission = PermissionCatalogEntry.objects.get(code=Permission.REALM_MAP_ITEM_CREATE)

    def call_api(self, method, path, *, actor=None, data=None, query=None, acting_entity=None):
        url = path + ("?" + urlencode(query) if query else "")
        factory = APIRequestFactory()
        if method in ("post", "patch", "put"):
            request = getattr(factory, method)(url, data or {}, format="json")
        else:
            request = getattr(factory, method)(url)
        if actor is not None:
            force_authenticate(request, user=actor)
            request.entity = acting_entity or actor.entity
        match = resolve(path)
        response = match.func(request, **match.kwargs)
        response.render()
        return response

    def add_item(self, owner, *, audience="private", **values):
        return Item.objects.create(entity=owner, audience=audience, **{**_PLACE, **values})

    def viewport(self, actor, **query):
        return self.call_api("get", "/items/viewport/", actor=actor, query={**_VIEW, **query})

    def test_search_tokens_create_one_unclaimed_place_and_one_bookmark_per_owner(self):
        candidate = {**_PLACE, "address": "Manila", "provider": "geoapify", "external_id": "trail-id"}
        with patch("maps.places.get_maps_service") as provider:
            provider.return_value.search_places.return_value = {"places": [candidate], "attribution": "Geoapify"}
            token = self.call_api("get", "/places", actor=self.owner, query={"q": "Trail"}).data["places"][0]["place_token"]
        self.assertFalse(Place.objects.exists())
        rejected = self.call_api("post", "/items/", actor=self.owner, data={"place_token": token + "invalid"})
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(Place.objects.exists())
        response = self.call_api("post", "/items/", actor=self.owner, data={
            "place_token": token, "name": "Favorite trail", "latitude": -10, "longitude": 90,
        })
        self.assertEqual(response.status_code, 201, response.data)
        place = Place.objects.get()
        self.assertIsNone(place.owner_id)
        self.assertFalse(place.is_verified)
        item = response.data
        self.assertEqual(item["name"], "Favorite trail")
        self.assertEqual((item["place_id"], item["latitude"], item["longitude"]), (str(place.pk), place.latitude, place.longitude))
        duplicate = self.call_api("post", "/items/", actor=self.owner, data={"place_token": token})
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(str(duplicate.data["item_id"]), item["id"])
        second = self.call_api("post", "/items/", actor=self.friend, data={"place_id": str(place.pk)})
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data["name"], place.name)
        self.assertEqual(Item.objects.filter(place=place).count(), 2)
        self.assertEqual(Place.objects.count(), 1)
        edit = self.call_api("patch", f"/items/{item['id']}/", actor=self.owner, data={"latitude": 16})
        self.assertEqual(edit.status_code, 400)
        detach = self.call_api("patch", f"/items/{item['id']}/", actor=self.owner, data={
            "place_id": None, "latitude": 14.6, "longitude": 120.98,
        })
        self.assertIsNone(detach.data["place_id"])
        self.assertEqual(detach.data["latitude"], 14.6)

    def test_public_posts_and_moments_share_one_place_marker_and_keep_visibility(self):
        place = Place.objects.create(provider="geoapify", external_id="trail-id", **_PLACE)
        self.add_item(self.owner.entity, place=place, audience="connections")
        self.add_item(self.friend.entity, place=place, name="My walk")
        Connection.objects.create(
            action_by=self.owner.entity, involved_entity=self.friend.entity, status=True, type="single",
        )
        base = {"entity": self.owner.entity, "file_type": "text", "content_type": "text"}
        post = Post.objects.create(**base)
        moment = Post.objects.create(**base, on_feed=PostKind.MOMENT, expires_at=now() + timedelta(hours=1))
        for target in (post, moment):
            url = f"/posts/{target.pk}/location/"
            self.assertEqual(self.call_api("put", url, actor=self.friend, data={"place_id": str(place.pk)}).status_code, 404)
            response = self.call_api("put", url, actor=self.owner, data={"place_id": str(place.pk)})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["place_id"], str(place.pk))
        for values in (
            {"privacy_status": "private"}, {"privacy_status": "connections"}, {"is_archived": True}, {"approval": 0},
            {"on_feed": PostKind.MOMENT, "expires_at": now() - timedelta(minutes=1)},
        ):
            Post.objects.create(**base, map_place=place, **values)
        self.community.is_private = True
        self.community.save(update_fields=["is_private"])
        community_post = Post.objects.create(**base, map_place=place)
        PostTag.objects.create(post=community_post, entity=self.community.entity)
        self.assertEqual(self.viewport(self.outsider, zoom=2).data["places"], [])
        viewport = self.viewport(self.outsider).data
        self.assertEqual([row["place_id"] for row in viewport["places"]], [str(place.pk)])
        friend_view = self.viewport(self.friend).data
        self.assertEqual([row["place_id"] for row in friend_view["places"]], [str(place.pk)])
        self.assertEqual(friend_view["places"][0]["connection_bookmarks"]["count"], 1)
        self.assertEqual([row["name"] for row in self.viewport(self.friend).data["items"]], ["My walk"])
        posts_url = f"/places/{place.pk}/posts/"
        response = self.call_api("get", posts_url, actor=self.outsider)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["post_id"] for row in response.data["results"]}, {post.pk, moment.pk})
        self.assertTrue(all(row["map_info"]["place_id"] == str(place.pk) for row in response.data["results"]))
        Block.objects.create(blocker=self.owner.entity, blocked=self.outsider.entity)
        blocked_view = self.viewport(self.outsider).data
        self.assertEqual([row["place_id"] for row in blocked_view["places"]], [str(place.pk)])
        self.assertIsNone(blocked_view["places"][0]["connection_bookmarks"])
        self.assertEqual(self.call_api("get", posts_url, actor=self.outsider).data["count"], 0)

    def test_starting_a_route_registers_only_a_signed_search_destination(self):
        candidate = {**_PLACE, "address": "Manila", "provider": "geoapify", "external_id": "route-id", "type": "amenity"}
        with patch("maps.places.get_maps_service") as provider:
            provider.return_value.search_places.return_value = {"places": [candidate], "attribution": "Geoapify"}
            token = self.call_api("get", "/places", actor=self.owner, query={"q": "Trail"}).data["places"][0]["place_token"]
        url = "/places/destination/"
        self.assertFalse(Place.objects.exists())
        self.assertEqual(self.call_api("post", url, actor=self.owner, data={
            "latitude": 14.59, "longitude": 120.98,
        }).status_code, 400)
        self.assertEqual(self.call_api("post", url, actor=self.owner, data={"place_token": token + "bad"}).status_code, 400)
        first = self.call_api("post", url, actor=self.owner, data={"place_token": token})
        second = self.call_api("post", url, actor=self.friend, data={"place_token": token})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data, second.data)
        self.assertEqual(Place.objects.count(), 1)
        self.assertFalse(Item.objects.exists())
        self.assertFalse(first.data["is_verified"])
        self.assertIsNone(first.data["owner_id"])
        self.assertEqual(first.data["type"], "amenity")
        self.assertEqual(Place.objects.get().type, "amenity")
        self.assertEqual([row["place_id"] for row in self.viewport(self.outsider).data["places"]], [first.data["place_id"]])
        self.assertEqual(self.viewport(self.outsider, zoom=11).data["places"], [])
        self.assertEqual(self.viewport(self.outsider, east=120.975).data["places"], [])

    def test_catalog_uses_live_type_zoom_ranges_and_street_is_disabled_by_default(self):
        country = Place.objects.create(provider="geoapify", external_id="country", type="country", **_PLACE)
        city = Place.objects.create(provider="geoapify", external_id="city", type="city", **_PLACE)
        street = Place.objects.create(provider="geoapify", external_id="street", type="street", **_PLACE)
        building = Place.objects.create(provider="geoapify", external_id="building", type="building", **_PLACE)
        worldwide = {"west": -180, "east": 180, "south": -80, "north": 80}

        def ids(zoom, **query):
            return {row["place_id"] for row in self.viewport(self.outsider, zoom=zoom, **query).data["places"]}

        self.assertEqual(ids(4, **worldwide), {str(country.pk)})
        self.assertEqual(ids(12), {str(city.pk)})
        self.assertEqual(ids(16), {str(building.pk)})
        row = Variable.objects.get(pk="map_place_types")
        self.assertIs(row.value["street"]["is_active"], False)
        row.value["street"] = {"is_active": True, "min_zoom": 16, "max_zoom": 18}
        row.full_clean()
        row.save(update_fields=["value"])
        self.assertEqual(ids(16), {str(building.pk), str(street.pk)})
        self.assertEqual(ids(18), {str(building.pk), str(street.pk)})
        self.assertEqual(ids(18.01), {str(building.pk)})
        self.assertEqual(ids(17, east=120.975), set())

    def test_disabled_place_bookmark_overrides_are_scoped_to_owner_and_connections(self):
        place = Place.objects.create(provider="geoapify", external_id="street", type="street", **_PLACE)
        bookmark = self.add_item(self.owner.entity, place=place, audience="connections")
        Connection.objects.create(
            action_by=self.owner.entity, involved_entity=self.friend.entity, status=True, type="single",
        )
        key = str(place.pk)

        def shown(actor, zoom, **query):
            return {row["place_id"]: row for row in self.viewport(actor, zoom=zoom, **query).data["places"]}

        owner_place = shown(self.owner, 2)[key]
        self.assertIsNone(owner_place["connection_bookmarks"])
        self.assertEqual(shown(self.owner, 2, east=120.975), {})
        self.assertEqual(shown(self.friend, 2), {})
        self.assertEqual(shown(self.friend, 17)[key]["connection_bookmarks"]["count"], 1)
        self.assertEqual(shown(self.outsider, 17), {})
        bookmark.priority = Item.Priority.HIGH
        bookmark.save(update_fields=["priority"])
        self.assertEqual(shown(self.owner, 2, east=120.975), {})
        self.assertIn(key, shown(self.friend, 2))
        self.assertEqual(shown(self.friend, 2, east=120.975), {})
        bookmark.priority = Item.Priority.MAIN
        bookmark.save(update_fields=["priority"])
        self.assertIn(key, shown(self.owner, 2, east=120.975))
        self.assertEqual(shown(self.friend, 2, east=120.975), {})
        self.assertEqual(self.viewport(self.friend, zoom=2).data["items"][0]["priority"], "high")
        detail = self.call_api("get", f"/places/{place.pk}/", actor=self.outsider)
        self.assertEqual((detail.status_code, detail.data["type"]), (200, "street"))
        bookmark.delete()
        self.assertEqual(shown(self.owner, 17), {})
        self.assertEqual(shown(self.friend, 17), {})

    def test_place_art_uses_personal_then_realm_icon_and_keeps_connections_on_canonical_art(self):
        place = Place.objects.create(provider="geoapify", external_id="shared-art", type="amenity", **_PLACE)
        self.add_item(self.owner.entity, place=place, icon_key="star", audience="connections", use_custom_place_icon=True)
        Connection.objects.create(action_by=self.owner.entity, involved_entity=self.friend.entity, status=True, type="single")
        personal = self.call_api("get", f"/places/{place.pk}/", actor=self.owner).data
        self.assertEqual(personal["personal_bookmark_icon"]["key"], "star")
        self.assertTrue(personal["is_saved_by_viewer"])
        self.assertIsNone(personal["connection_bookmarks"])
        connection = self.call_api("get", f"/places/{place.pk}/", actor=self.friend).data
        self.assertIsNone(connection["personal_bookmark_icon"])
        self.assertIsNone(connection["realm_bookmark_icon"])
        self.assertEqual(connection["connection_bookmarks"]["count"], 1)
        self.assertFalse(connection["is_saved_by_viewer"])

        realm = self.add_item(self.community.entity, place=place, icon_key="park", audience="members",
                              priority="high", use_custom_place_icon=True)
        viewer = self.viewport(self.member, zoom=2).data["places"][0]
        self.assertEqual(viewer["place_id"], str(place.pk))
        self.assertEqual(viewer["realm_bookmark_icon"]["key"], "park")
        self.assertEqual(viewer["realm_bookmarks"]["people"][0]["entity_id"], str(self.community.entity_id))
        self.assertEqual(viewer["realm_bookmarks"]["people"][0]["realm_type"], "community")
        self.assertIsNone(viewer["personal_bookmark_icon"])
        self.assertFalse(viewer["is_saved_by_viewer"])
        self.assertIsNone(self.call_api("get", f"/places/{place.pk}/", actor=self.friend).data["realm_bookmarks"])
        owner_view = self.call_api("get", f"/places/{place.pk}/", actor=self.owner).data
        self.assertEqual(owner_view["personal_bookmark_icon"]["key"], "star")
        self.assertEqual(owner_view["realm_bookmark_icon"]["key"], "park")
        both = self.viewport(self.owner, zoom=2).data
        self.assertEqual(len(both["places"]), 1)
        self.assertEqual(len(both["items"]), 1)
        self.assertEqual(both["items"][0]["source"]["entity_id"], str(self.owner.entity_id))
        self.assertEqual(both["places"][0]["realm_bookmarks"]["people"][0]["realm_type"], "community")
        self.assertTrue(both["places"][0]["is_saved_by_viewer"])
        sources = self.call_api("get", f"/places/{place.pk}/bookmarks/", actor=self.member, query={"source": "realms"})
        self.assertEqual(sources.data["count"], 1)
        realm.audience = "private"
        realm.save(update_fields=["audience"])
        self.assertIsNone(self.call_api("get", f"/places/{place.pk}/", actor=self.member).data["realm_bookmarks"])

    def test_default_pin_can_be_explicitly_chosen_and_reset_for_a_linked_place(self):
        place = Place.objects.create(provider="geoapify", external_id="default-icon", **_PLACE)
        created = self.call_api("post", "/items/", actor=self.owner, data={
            "place_id": str(place.pk), "icon_key": "pin",
        })
        self.assertEqual(created.status_code, 201, created.data)
        self.assertTrue(created.data["use_custom_place_icon"])
        with patch("maps.places.get_maps_service") as provider:
            provider.return_value.search_places.return_value = {"places": [], "attribution": None}
            for actor, expected in ((self.owner, "pin"), (self.friend, None)):
                search = self.call_api("get", "/places", actor=actor, query={"q": place.name})
                self.assertEqual(search.data["places"][0].get("personal_bookmark_icon", {}).get("key"), expected)
        updated = self.call_api("patch", f"/items/{created.data['id']}/", actor=self.owner,
                                data={"use_custom_place_icon": False})
        self.assertEqual(updated.status_code, 200)
        details = self.call_api("get", f"/places/{place.pk}/", actor=self.owner).data
        self.assertIsNone(details["personal_bookmark_icon"])
        self.assertTrue(details["is_saved_by_viewer"])

    def test_scoped_place_saved_badge_tracks_the_viewers_own_bookmark(self):
        place = Place.objects.create(provider="geoapify", external_id="shared-saved-badge", **_PLACE)
        self.add_item(self.community.entity, place=place, audience="members")
        self.assertFalse(self.viewport(self.member, handle=self.community.slug).data["places"][0]["is_saved_by_viewer"])
        own = self.add_item(self.member.entity, place=place)
        scoped = self.viewport(self.member, handle=self.community.slug).data["places"][0]
        self.assertIsNone(scoped["personal_bookmark_icon"])
        self.assertTrue(scoped["is_saved_by_viewer"])
        with patch("maps.places.get_maps_service") as provider:
            provider.return_value.search_places.return_value = {"places": [], "attribution": None}
            result = self.call_api("get", "/places", actor=self.member, query={"q": place.name}).data["places"][0]
            self.assertTrue(result["is_saved_by_viewer"])
        own.delete()
        self.assertFalse(self.viewport(self.member, handle=self.community.slug).data["places"][0]["is_saved_by_viewer"])

    def test_place_counts_only_visible_connections_bookmarks_without_collapsing_the_count(self):
        place = Place.objects.create(provider="geoapify", external_id="shared", **_PLACE)
        connections = [self.owner, self.admin, self.member, self.friend, self.person("blocked-friend")]
        for person in connections:
            Connection.objects.create(
                action_by=person.entity, involved_entity=self.outsider.entity, status=True, type="single",
            )
            self.add_item(person.entity, place=place, audience="connections")
        Block.objects.create(blocker=connections[-1].entity, blocked=self.outsider.entity)
        private = self.person("private-friend")
        Connection.objects.create(
            action_by=private.entity, involved_entity=self.outsider.entity, status=True, type="single",
        )
        self.add_item(private.entity, place=place)
        self.add_item(self.outsider.entity, place=place, audience="connections")
        self.add_item(self.person("unrelated").entity, place=place, audience="connections")
        result = self.viewport(self.outsider).data["places"][0]
        summary = result["connection_bookmarks"]
        self.assertEqual(summary["count"], 4)
        self.assertEqual(len(summary["people"]), 3)
        self.assertLessEqual({person["entity_id"] for person in summary["people"]},
                             {str(person.entity_id) for person in connections[:-1]})
        detail = self.call_api("get", f"/places/{place.pk}/", actor=self.outsider)
        self.assertEqual(summary, detail.data["connection_bookmarks"])
        url = f"/places/{place.pk}/bookmarks/"
        first = self.call_api("get", url, actor=self.outsider, query={"page_size": 2})
        second = self.call_api("get", url, actor=self.outsider, query={"page_size": 2, "page": 2})
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first["Cache-Control"], "private, no-store")
        self.assertEqual((first.data["count"], second.data["count"]), (4, 4))
        self.assertIsNotNone(first.data["next"])
        self.assertIsNone(second.data["next"])
        people = first.data["results"] + second.data["results"]
        self.assertEqual(people[:3], summary["people"])
        self.assertEqual({person["entity_id"] for person in people},
                         {str(person.entity_id) for person in connections[:-1]})
        self.assertEqual(self.call_api("get", f"/places/{uuid4()}/bookmarks/", actor=self.outsider).status_code, 404)
        self.assertIn(self.call_api("get", url).status_code, (401, 403))

        Item.objects.filter(entity=self.owner.entity, place=place).update(audience=Item.Audience.PRIVATE)
        refreshed = self.call_api("get", url, actor=self.outsider).data
        self.assertEqual(refreshed["count"], 3)
        self.assertNotIn(str(self.owner.entity_id), [person["entity_id"] for person in refreshed["results"]])

    def test_manual_post_location_uses_coordinates_without_creating_place(self):
        post = Post.objects.create(entity=self.owner.entity, file_type="text", content_type="text")
        url = f"/posts/{post.pk}/location/"
        item = self.add_item(self.owner.entity)
        response = self.call_api("put", url, actor=self.owner, data={"item_id": str(item.pk)})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["place_id"])
        self.assertFalse(Place.objects.exists())
        self.assertEqual(self.viewport(self.outsider).data["content_pins"][0]["post_id"], post.pk)
        self.assertEqual(self.call_api("delete", url, actor=self.owner).status_code, 204)
        self.assertEqual(self.viewport(self.outsider).data["content_pins"], [])

    def test_publishing_a_search_result_creates_a_place_without_a_bookmark(self):
        post = Post.objects.create(entity=self.owner.entity, file_type="text", content_type="text")
        candidate = {**_PLACE, "address": "Manila", "provider": "geoapify", "external_id": "trail-id"}
        with patch("maps.places.get_maps_service") as provider:
            provider.return_value.search_places.return_value = {"places": [candidate], "attribution": "Geoapify"}
            token = self.call_api("get", "/places", actor=self.owner, query={"q": "Trail"}).data["places"][0]["place_token"]
        for _ in range(2):
            result = self.call_api("put", f"/posts/{post.pk}/location/", actor=self.owner, data={"place_token": token})
            self.assertEqual(result.status_code, 200, result.data)
        place = Place.objects.get()
        self.assertEqual(result.data["place_id"], str(place.pk))
        self.assertIsNone(place.owner_id)
        self.assertFalse(Item.objects.exists())

    def test_personal_crud_and_server_managed_fields(self):
        self.assertEqual(self.call_api("get", "/items/").status_code, 403)
        response = self.call_api("post", "/items/", actor=self.owner, data={
            **_PLACE, "kind": "place", "name": "  Favorite trail entrance  ",
            "address": "Manila", "description": "Gate near the main road", "icon_key": "trail",
        })
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["priority"], "low")
        item = response.data
        self.assertEqual(item["name"], "Favorite trail entrance")
        self.assertEqual(item["audience"], "private")
        self.assertEqual(item["source"]["entity_id"], str(self.owner.entity_id))
        self.assertEqual(item["source"]["map_path"], "/mapowner/map")
        self.assertEqual(item["icon"]["glyph"], "hiking")
        self.assertTrue(item["can_edit"])
        url = f"/items/{item['id']}/"
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 404)
        self.assertEqual(self.call_api("post", "/items/", actor=self.owner, data={
            **_PLACE, "entity_id": str(self.friend.entity_id),
        }).status_code, 403)
        for change in ({"ranking_score": 999}, {"entity_id": str(self.friend.entity_id)}, {"kind": "route"}):
            self.assertEqual(self.call_api("patch", url, actor=self.owner, data=change).status_code, 400)
        self.assertEqual(self.call_api("patch", url, actor=self.owner, data={
            "name": "Updated entrance", "audience": "connections",
        }).data["name"], "Updated entrance")
        self.assertEqual(self.call_api("delete", url, actor=self.owner).status_code, 204)
        self.assertFalse(Item.objects.exists())

    def test_connections_scope_and_revocation_for_list_viewport_and_detail(self):
        item = self.add_item(self.owner.entity, audience="connections")
        self.add_item(self.owner.entity, name="Private stop")
        edge = Connection.objects.create(
            action_by=self.friend.entity, involved_entity=self.owner.entity, status=False, type="single",
        )
        url = f"/items/{item.id}/"
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 404)
        self.assertEqual(self.viewport(self.friend).data["items"], [])
        edge.status = True
        edge.save(update_fields=["status"])
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 200)
        self.assertEqual(self.call_api("delete", url, actor=self.friend).status_code, 403)
        shared = self.call_api("get", "/items/", actor=self.friend, query={"scope": "shared"}).data
        self.assertEqual([str(row["id"]) for row in shared["results"]], [str(item.pk)])
        self.assertEqual([row["id"] for row in self.viewport(self.friend).data["items"]], [str(item.pk)])
        self.assertEqual(self.viewport(self.friend, zoom=2).data["items"], [])
        self.assertEqual(self.viewport(self.outsider).data["items"], [])
        self.assertEqual(len(self.viewport(self.friend, handle="mapowner").data["items"]), 1)

        block = Block.objects.create(blocker=self.owner.entity, blocked=self.friend.entity)
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 404)
        self.assertEqual(self.viewport(self.friend).data["items"], [])
        self.assertEqual(self.viewport(self.friend, handle="mapowner").status_code, 404)
        self.assertEqual(self.call_api("get", "/items/", actor=self.friend, query={"scope": "shared"}).data["count"], 0)
        block.delete()
        Item.objects.filter(pk=item.pk).update(audience=Item.Audience.PRIVATE)
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 404)
        self.assertEqual(self.viewport(self.friend).data["items"], [])
        self.assertEqual(self.viewport(self.friend, handle="mapowner").data["items"], [])
        Item.objects.filter(pk=item.pk).update(audience=Item.Audience.CONNECTIONS)
        edge.delete()
        self.assertEqual(self.call_api("get", url, actor=self.friend).status_code, 404)
        self.assertEqual(self.viewport(self.friend).data["items"], [])

    def test_shared_main_pins_are_high_priority_for_connections(self):
        Connection.objects.create(
            action_by=self.owner.entity, involved_entity=self.friend.entity, status=True, type="single",
        )
        nearby = self.add_item(self.owner.entity, audience="connections", priority="main")
        distant = self.add_item(self.owner.entity, audience="connections", priority="main", longitude=144)
        for scope in ({}, {"handle": "mapowner"}):
            rows = self.viewport(self.friend, zoom=2, **scope).data["items"]
            self.assertEqual([(row["id"], row["priority"]) for row in rows], [(str(nearby.pk), "high")])
        shared = self.call_api("get", "/items/", actor=self.friend, query={"scope": "shared"}).data["results"]
        self.assertEqual({row["priority"] for row in shared}, {"high"})
        detail = self.call_api("get", f"/items/{distant.pk}/", actor=self.friend)
        self.assertEqual(detail.data["priority"], "high")
        self.assertEqual({row["priority"] for row in self.viewport(self.owner, zoom=2).data["items"]}, {"main"})

    def test_create_retry_uses_one_item_and_cannot_reassign_the_id(self):
        item_id = str(uuid4())
        payload = {**_PLACE, "id": item_id}
        first = self.call_api("post", "/items/", actor=self.owner, data=payload)
        retry = self.call_api("post", "/items/", actor=self.owner, data=payload)
        self.assertEqual((first.status_code, retry.status_code), (201, 200))
        self.assertEqual(first.data["id"], retry.data["id"])
        self.assertEqual(self.call_api("post", "/items/", actor=self.owner,
                                       data={**payload, "name": "Different"}).status_code, 409)
        self.assertEqual(self.call_api("post", "/items/", actor=self.friend, data=payload).status_code, 409)
        self.assertEqual(Item.objects.count(), 1)

    def test_seeded_permission_and_realm_creation_from_personal_identity(self):
        self.assertEqual(list(self.permission.realm_types.values_list("code", flat=True)), ["community"])
        self.assertTrue(get_default_role("admin", realm=self.community).permissions.filter(pk=self.permission.pk).exists())
        self.assertFalse(get_default_role("admin", realm=self.page).permissions.filter(pk=self.permission.pk).exists())
        data = {**_PLACE, "entity_id": str(self.community.entity_id), "audience": "members"}
        for actor in (self.owner, self.admin):
            with self.subTest(actor=actor.username):
                saved = self.call_api("post", "/items/", actor=actor, data=data)
                self.assertEqual(saved.status_code, 201, saved.data)
                self.assertEqual(saved.data["source"]["entity_id"], str(self.community.entity_id))
                self.assertTrue(saved.data["can_edit"])
        self.assertEqual(self.call_api("post", "/items/", actor=self.member, data=data).status_code, 403)
        self.assertEqual(self.call_api("post", "/items/", actor=self.outsider, data=data).status_code, 404)
        self.membership.role.permissions.add(self.permission)
        created = self.call_api("post", "/items/", actor=self.member, data=data)
        self.assertEqual(created.status_code, 201, created.data)
        self.assertFalse(created.data["can_edit"])
        self.assertEqual(self.call_api("patch", f"/items/{created.data['id']}/", actor=self.member,
                                       data={"name": "Edited"}).status_code, 403)
        self.assertEqual(self.call_api("post", "/items/", actor=self.member,
                                       data={**data, "audience": "private"}).status_code, 400)
        EntityPermission.objects.create(entity=self.member.entity, realm=self.community,
                                        permission=self.permission, effect="deny")
        self.assertEqual(self.call_api("post", "/items/", actor=self.member, data=data).status_code, 403)
        self.assertEqual(self.call_api("patch", f"/items/{created.data['id']}/", actor=self.admin,
                                       data={"audience": "private"}).status_code, 200)
        self.assertEqual(self.call_api("get", f"/items/{created.data['id']}/", actor=self.member).status_code, 404)

    def test_active_page_manages_and_shares_map_items_via_its_own_connections(self):
        membership = self.join(self.owner, self.page, "owner")
        as_page = {"actor": self.owner, "acting_entity": self.page.entity}
        sources = self.call_api("get", "/items/sources/", **as_page).data
        self.assertTrue(sources["personal"]["can_create"])
        self.assertEqual(sources["personal"]["realm_type"], "page")
        self.assertEqual(sources["results"], [])
        with self.subTest("switching identity is required"):
            self.assertEqual(self.call_api("post", "/items/", actor=self.owner, data={
                **_PLACE, "entity_id": str(self.page.entity_id),
            }).status_code, 404)
        with self.subTest("page items cannot be shared with community members"):
            self.assertEqual(self.call_api("post", "/items/", **as_page, data={
                **_PLACE, "audience": "members",
            }).status_code, 400)
        pin = self.call_api("post", "/items/", **as_page, data=_PLACE)
        self.assertEqual(pin.status_code, 201, pin.data)
        self.assertTrue(pin.data["can_edit"])
        self.assertEqual(pin.data["source"]["entity_id"], str(self.page.entity_id))
        place = Place.objects.create(provider="geoapify", external_id="page-bookmark", **_PLACE)
        bookmark = self.call_api("post", "/items/", **as_page, data={
            "entity_id": str(self.page.entity_id), "place_id": str(place.pk),
            "icon_key": "star", "audience": "connections",
        })
        self.assertEqual(bookmark.status_code, 201, bookmark.data)
        own_map = self.call_api("get", "/items/viewport/", **as_page, query={**_VIEW, "zoom": 2, "handle": "map-page"})
        self.assertEqual(own_map.status_code, 200, own_map.data)
        self.assertEqual(len(own_map.data["items"]), 2)
        self.assertEqual(own_map.data["places"][0]["personal_bookmark_icon"]["key"], "star")
        self.assertTrue(own_map.data["places"][0]["is_saved_by_viewer"])
        self.assertIsNone(own_map.data["places"][0]["realm_bookmarks"])
        path = f"/items/{bookmark.data['id']}/"
        self.assertEqual(self.call_api("get", path, actor=self.owner).status_code, 404)
        self.assertEqual(self.call_api("get", path, actor=self.admin).status_code, 404)
        Connection.objects.create(action_by=self.owner.entity, involved_entity=self.friend.entity, status=True, type="single")
        self.assertEqual(self.call_api("get", path, actor=self.friend).status_code, 404)
        Connection.objects.create(action_by=self.friend.entity, involved_entity=self.page.entity, status=True, type="single")
        shared = self.call_api("get", "/items/", actor=self.friend, query={"scope": "shared"}).data
        self.assertEqual([item["id"] for item in shared["results"]], [bookmark.data["id"]])
        page_map = self.call_api("get", "/items/", actor=self.friend, query={"handle": "map-page"}).data
        self.assertEqual([item["id"] for item in page_map["results"]], [bookmark.data["id"]])
        self.assertEqual(self.call_api("patch", path, actor=self.friend, data={"icon_key": "pin"}).status_code, 403)
        attributed = self.call_api("get", f"/places/{place.pk}/", actor=self.friend).data
        self.assertEqual(attributed["connection_bookmarks"]["people"][0]["entity_id"], str(self.page.entity_id))
        self.assertIsNone(attributed["personal_bookmark_icon"])
        self.assertIsNone(attributed["realm_bookmark_icon"])
        self.assertFalse(attributed["is_saved_by_viewer"])
        self.assertEqual(self.call_api("patch", path, **as_page, data={"icon_key": "pin"}).status_code, 200)
        self.assertEqual(self.call_api("delete", path, **as_page).status_code, 204)
        membership.delete()
        self.assertEqual(self.call_api("post", "/items/", **as_page, data=_PLACE).status_code, 403)

    def test_connections_scope_uses_entity_relationships_beyond_users_and_pages(self):
        entity = Entity.objects.create(type="bot")
        bot = Bot.objects.create(entity=entity, name="Trail Guide", handle="trail-guide")
        shared = self.add_item(entity, audience="connections")
        self.add_item(entity, audience="private")
        Connection.objects.create(action_by=entity, involved_entity=self.member.entity, status=True, type="single")
        items = self.call_api("get", "/items/", actor=self.member, query={"scope": "shared"}).data["results"]
        self.assertEqual([(item["id"], item["source"]["type"]) for item in items], [(str(shared.pk), "bot")])
        self.assertEqual(self.call_api("get", f"/items/{shared.pk}/", actor=self.friend).status_code, 404)
        bot.is_active = False
        bot.save(update_fields=["is_active"])
        self.assertEqual(self.call_api("get", f"/items/{shared.pk}/", actor=self.member).status_code, 404)

    def test_existing_admins_are_seeded_idempotently_without_changing_custom_roles(self):
        admin_role = get_default_role("admin", realm=self.community)
        admin_role.permissions.remove(self.permission)
        other_role = self.community.owned_roles.create(name="Admin")
        seed = import_module("entity.migrations.0032_community_map_item_permission").seed_permission
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                seed(apps, SimpleNamespace(connection=connection))
        self.assertEqual(admin_role.permissions.filter(pk=self.permission.pk).count(), 1)
        self.assertFalse(other_role.permissions.filter(pk=self.permission.pk).exists())
        self.assertFalse(get_default_role("member", realm=self.community).permissions.filter(pk=self.permission.pk).exists())

    def test_sources_return_joined_communities_and_actor_specific_create_access(self):
        data = self.call_api("get", "/items/sources/", actor=self.admin).data
        self.assertTrue(data["personal"]["can_create"])
        self.assertEqual(data["personal"]["handle"], "mapadmin")
        self.assertEqual(data["min_zoom"], 12)
        self.assertEqual({row["handle"]: row["can_create"] for row in data["results"]}, {
            "manila-riders": True,
        })
        self.assertEqual({row["handle"]: row["can_save_private"] for row in data["results"]}, {
            "manila-riders": True,
        })
        self.assertFalse(data["personal"]["is_verified"])
        Account.objects.filter(pk=self.admin.pk).update(is_badged=True)
        Realm.objects.filter(pk=self.community.pk).update(is_verified=True)
        self.admin.refresh_from_db()
        labels = self.call_api("get", "/items/sources/", actor=self.admin).data
        self.assertTrue(labels["personal"]["is_verified"])
        self.assertEqual({row["handle"]: row["is_verified"] for row in labels["results"]}, {
            "manila-riders": True,
        })
        def save_to(account):
            return self.call_api("get", "/items/sources/", actor=account, query={"can_create": "true"}).data["results"]

        self.assertEqual([row["handle"] for row in save_to(self.owner)], ["manila-riders"])
        self.assertEqual([row["handle"] for row in save_to(self.admin)], ["manila-riders"])
        self.assertEqual(save_to(self.member), [])
        self.membership.role.permissions.add(self.permission)
        self.assertEqual([row["handle"] for row in save_to(self.member)], ["manila-riders"])
        self.assertFalse(save_to(self.member)[0]["can_save_private"])
        self.membership.delete()
        self.assertEqual(save_to(self.member), [])

    def test_mixed_viewport_and_scoped_communities_use_current_memberships(self):
        personal = self.add_item(self.member.entity, name="My café")
        realm_pin = self.add_item(self.community.entity, audience="members", name="Club parking")
        self.add_item(self.community.entity, audience="private", name="Draft")
        self.add_item(self.community.entity, audience="members", latitude=16)
        elsewhere = self.realm("another-community", self.outsider)
        self.add_item(elsewhere.entity, audience="members")
        parent = self.realm("parent-server", self.owner, kind="server")
        child = self.realm("joined-channel", self.owner, kind="group", parent=parent)
        self.join(self.member, child)
        child_pin = self.add_item(child.entity, audience="members", name="Channel stop")
        data = self.viewport(self.member).data
        self.assertEqual({str(row["id"]) for row in data["items"]}, {str(personal.pk), str(realm_pin.pk)})
        self.assertEqual(self.viewport(self.member, handle="joined-channel").status_code, 404)
        self.assertEqual(self.call_api("get", f"/items/{child_pin.pk}/", actor=self.member).status_code, 404)
        self.assertEqual(self.call_api("get", "/items/", actor=self.admin, query={
            "entity_id": self.page.entity_id,
        }).status_code, 404)
        club = self.viewport(self.member, handle="manila-riders").data
        self.assertEqual(club["source"]["map_path"], "/manila-riders/map")
        self.assertEqual(club["items"][0]["source"]["avatar_url"], "https://example.com/avatar.png")
        self.assertEqual([row["name"] for row in club["items"]], ["Club parking"])
        self.assertEqual(self.viewport(self.outsider, handle="manila-riders").status_code, 404)
        managed = self.viewport(self.admin, handle="manila-riders").data
        self.assertEqual({row["name"] for row in managed["items"]}, {"Club parking", "Draft"})
        group = self.call_api("get", "/items/", actor=self.member, query={
            "entity_id": self.community.entity_id, "q": "club", "page_size": 1,
        }).data
        self.assertEqual(group["count"], 1)
        self.assertEqual(group["results"][0]["name"], "Club parking")
        self.assertEqual(self.call_api("get", "/items/", actor=self.member).data["count"], 1)
        self.membership.delete()
        self.assertEqual(self.call_api("get", f"/items/{realm_pin.pk}/", actor=self.member).status_code, 404)
        self.assertEqual(len(self.viewport(self.member).data["items"]), 1)

    def test_overview_limits_and_optional_viewport_footprint(self):
        self.add_item(self.owner.entity, name="Inside", latitude=14.583, longitude=120.974)
        self.add_item(self.owner.entity, name="Outside outline", latitude=14.606, longitude=120.998)
        bounds = {"west": -180, "east": 180, "south": -80, "north": 80}
        self.assertEqual(len(self.viewport(self.owner, zoom=1, **bounds).data["items"]), 2)
        self.assertEqual(len(self.viewport(self.owner, zoom=18, **bounds).data["items"]), 2)
        self.assertEqual(self.viewport(self.owner, north="nan").status_code, 400)
        self.assertEqual(self.viewport(self.owner, footprint="[[0]]").status_code, 400)
        footprint = "[[120.97,14.57],[121,14.57],[120.97,14.61]]"
        response = self.viewport(self.owner, footprint=footprint)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["name"] for row in response.data["items"]], ["Inside"])
        self.assertEqual(len(self.viewport(self.owner).data["items"]), 2)

    def test_antimeridian_filter_and_viewport_limit_ignore_ranking_score(self):
        self.add_item(self.owner.entity, name="West", latitude=1, longitude=179.98)
        self.add_item(self.owner.entity, name="East", latitude=1, longitude=-179.98)
        self.add_item(self.owner.entity, name="Far away", latitude=1, longitude=20)
        response = self.viewport(
            self.owner, west=179.95, east=-179.95, south=.95, north=1.05,
            footprint="[[179.95,0.95],[-179.95,0.95],[-179.95,1.05],[179.95,1.05]]",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["name"] for row in response.data["items"]}, {"West", "East"})
        Item.objects.bulk_create([
            Item(id=uuid4(), entity=self.community.entity, audience=Item.Audience.MEMBERS,
                 ranking_score=i, **_PLACE)
            for i in range(MAX_VIEWPORT_ITEMS + 2)
        ])
        rows = self.viewport(self.owner).data
        self.assertTrue(rows["truncated"])
        self.assertEqual(len(rows["items"]), MAX_VIEWPORT_ITEMS)
        ids = [str(row["id"]) for row in rows["items"]]
        self.assertEqual(ids, sorted(ids))
        self.assertNotIn("ranking_score", rows["items"][0])

    def test_priority_validation_and_visibility_at_every_zoom(self):
        response = self.call_api("post", "/items/", actor=self.member, data={
            **_PLACE, "priority": "high",
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["priority"], "high")
        personal = response.data["id"]
        url = f"/items/{personal}/"
        self.assertEqual(self.call_api("patch", url, actor=self.member,
                                       data={"priority": "highest"}).status_code, 400)
        self.assertEqual(self.call_api("patch", url, actor=self.member,
                                       data={"priority": "scheduled"}).data["priority"], "scheduled")
        main = self.add_item(self.member.entity, priority="main", longitude=144)
        high = self.add_item(self.community.entity, audience="members", priority="high")
        low = self.add_item(self.community.entity, audience="members", priority="low")
        self.add_item(self.community.entity, audience="members", priority="high", longitude=145)
        self.add_item(self.community.entity, priority="high")
        self.add_item(self.member.entity, priority="low", longitude=130)

        def ids(response):
            self.assertEqual(response.status_code, 200)
            return {str(row["id"]) for row in response.data["items"]}

        self.assertEqual(ids(self.viewport(self.member, zoom=2)),
                         {str(main.pk), str(high.pk), str(personal)})
        self.assertEqual(ids(self.viewport(self.member, zoom=12)),
                         {str(main.pk), str(high.pk), str(low.pk), str(personal)})
        in_bounds_outside_footprint = self.add_item(
            self.community.entity, audience="members", priority="high", latitude=14.606, longitude=120.998,
        )
        self.assertIn(str(in_bounds_outside_footprint.pk), ids(self.viewport(self.member, zoom=2)))
        footprint = "[[120.97,14.57],[121,14.57],[121,14.585],[120.97,14.605]]"
        self.assertEqual(ids(self.viewport(self.member, zoom=2, footprint=footprint)),
                         {str(main.pk), str(high.pk), str(personal)})
        in_bounds_outside_footprint.delete()
        self.assertEqual(ids(self.viewport(self.member, zoom=2, handle="manila-riders")),
                         {str(high.pk)})
        self.assertEqual(ids(self.viewport(self.member, zoom=2, handle="mapmember")), {str(main.pk), str(personal)})
        self.assertEqual(ids(self.viewport(self.outsider, zoom=2)), set())
        self.membership.delete()
        self.assertEqual(ids(self.viewport(self.member, zoom=2)), {str(main.pk), str(personal)})

    def test_main_priority_is_reserved_for_personal_pins(self):
        data = {**_PLACE, "entity_id": str(self.community.entity_id), "audience": "members"}
        result = self.call_api("post", "/items/", actor=self.owner, data={**data, "priority": "main"})
        self.assertEqual(result.status_code, 400)
        self.assertIn("priority", result.data)
        result = self.call_api("post", "/items/", actor=self.owner, data={**data, "priority": "high"})
        self.assertEqual(result.status_code, 201)
        pin_id = result.data["id"]
        result = self.call_api("patch", f"/items/{pin_id}/", actor=self.admin, data={"priority": "main"})
        self.assertEqual(result.status_code, 400)
        self.assertIn("priority", result.data)
        self.assertEqual(self.viewport(self.member, zoom=2).data["items"][0]["priority"], "high")
        personal = self.call_api("post", "/items/", actor=self.owner, data={**_PLACE, "priority": "main"})
        self.assertEqual(personal.status_code, 201)
        self.assertEqual(personal.data["priority"], "main")

    def test_existing_community_main_pins_migrate_to_high(self):
        community_pin = self.add_item(self.community.entity, audience="members", priority="main", longitude=144)
        private_pin = self.add_item(self.community.entity, priority="main")
        personal_pin = self.add_item(self.owner.entity, priority="main")
        self.assertEqual(self.viewport(self.member, zoom=2).data["items"], [])
        migrate = import_module("maps.migrations.0006_cap_community_pin_priority").cap_community_pin_priority
        migrate(apps, SimpleNamespace(connection=connection))
        community_pin.refresh_from_db()
        private_pin.refresh_from_db()
        personal_pin.refresh_from_db()
        self.assertEqual(community_pin.priority, "high")
        self.assertEqual(private_pin.priority, "high")
        self.assertEqual(personal_pin.priority, "main")

    def test_catalog_validates_config_and_preserves_retired_artwork(self):
        existing = self.add_item(self.owner.entity, icon_key="trail")
        config = Variable.objects.get(pk="map_pin_icons")
        icons = config.value["icons"]
        next(icon for icon in icons if icon["key"] == "trail")["is_active"] = False
        icons.append({
            "key": "landmark", "label": "Landmark", "image_url": "https://example.com/pin.png",
            "sort_order": 90, "is_active": True,
        })
        config.full_clean()
        config.save(update_fields=["value"])
        catalog = self.call_api("get", "/pin-icons/", actor=self.owner).data["icons"]
        self.assertIn("landmark", {icon["key"] for icon in catalog})
        self.assertNotIn("trail", {icon["key"] for icon in catalog})
        stored_icon = self.call_api("get", f"/items/{existing.pk}/", actor=self.owner).data["icon"]
        self.assertEqual(stored_icon["glyph"], "hiking")
        self.assertFalse(stored_icon["is_active"])
        self.assertEqual(self.call_api("patch", f"/items/{existing.pk}/", actor=self.owner,
                                       data={"name": "New label", "icon_key": "trail"}).status_code, 200)
        self.assertEqual(self.call_api("post", "/items/", actor=self.owner,
                                       data={**_PLACE, "icon_key": "trail"}).status_code, 400)
        config.value = {"icons": [{"key": "pin", "label": "Pin", "image_url": "javascript:alert(1)"}]}
        with self.assertRaises(ValidationError):
            config.full_clean()
