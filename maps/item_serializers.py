from collections.abc import Mapping
from urllib.parse import quote

from rest_framework import serializers

from entity.utils import get_entity_name, get_entity_profile_path, get_entity_profile_picture

from .models import Item
from .pin_icons import DEFAULT_ICON
from .places import place_data
from .serializers import PlaceSelectionSerializer


def item_source(entity, *, realm=None):
    if realm is None and entity.type == "realm":
        realm = entity.realms
    if realm is None:
        handle = get_entity_profile_path(entity)
        name = get_entity_name(entity)
        avatar = get_entity_profile_picture(entity)
        realm_type = None
        if entity.type == "user":
            verified = entity.users.is_badged
        else:
            verified = getattr(getattr(entity, "bots", None), "is_verified", False)
    else:
        handle = realm.slug or realm.realm_id
        name = realm.name
        avatar = realm.profile if realm.profile not in ("N/A", "none") else None
        realm_type = realm.type
        verified = realm.is_verified
    return {
        "entity_id": str(entity.pk),
        "type": entity.type,
        "realm_type": realm_type,
        "handle": handle,
        "name": name.strip() or handle,
        "avatar_url": avatar or None,
        "is_verified": verified,
        "map_path": f"/{quote(handle, safe='')}/map" if handle else None,
    }


def validate_priority_for_owner(owner, priority):
    if owner.type != "user" and priority == Item.Priority.MAIN:
        raise serializers.ValidationError({"priority": "High is the highest priority for community pins."})


class ItemReadSerializer(serializers.ModelSerializer):
    source = serializers.SerializerMethodField()
    icon = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    priority = serializers.SerializerMethodField()
    place_id = serializers.UUIDField(read_only=True)
    place = serializers.SerializerMethodField()

    class Meta:
        model = Item
        fields = (
            "id", "kind", "name", "description", "address", "latitude", "longitude",
            "icon_key", "icon", "priority", "audience", "source", "can_edit", "created_at", "updated_at",
            "place_id", "place", "use_custom_place_icon",
        )

    def get_source(self, item):
        return item_source(item.entity)

    def get_place(self, item):
        return place_data(item.place) if item.place_id else None

    def get_icon(self, item):
        return self.context["icons"].get(item.icon_key, self.context["icons"].get("pin", DEFAULT_ICON))

    def get_priority(self, item):
        if (
            item.priority == Item.Priority.MAIN
            and item.audience == Item.Audience.CONNECTIONS
            and str(item.entity_id) != str(self.context["actor"].pk)
        ):
            return Item.Priority.HIGH
        return item.priority

    def get_can_edit(self, item):
        if item.entity.type == "user":
            return str(item.entity_id) == str(self.context["actor"].pk)
        return item.entity.realms.type == "community" and item.realm_manager


class ItemWriteSerializer(PlaceSelectionSerializer):
    place_id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(max_length=120, required=False)
    description = serializers.CharField(max_length=1000, allow_blank=True, required=False)
    address = serializers.CharField(max_length=500, allow_blank=True, required=False)
    icon_key = serializers.SlugField(max_length=64, required=False)
    use_custom_place_icon = serializers.BooleanField(required=False)
    priority = serializers.ChoiceField(choices=Item.Priority.values, required=False)
    audience = serializers.ChoiceField(choices=Item.Audience.values, required=False)

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            extra = set(data) - self.fields.keys()
            if extra:
                raise serializers.ValidationError({key: "This field cannot be set." for key in sorted(extra)})
        return super().to_internal_value(data)

    def validate_icon_key(self, key):
        if self.instance is not None and key == self.instance.icon_key:
            return key
        if not self.context["icons"].get(key, {}).get("is_active"):
            raise serializers.ValidationError("Choose an active map icon.")
        return key

    def validate(self, attrs):
        if attrs.get("place_id") and "place_token" in attrs:
            raise serializers.ValidationError({"place_id": "Choose a place ID or a search result."})
        if self.instance is None:
            if not attrs.get("place_id") and "place_token" not in attrs:
                missing = {field: "This field is required." for field in ("name", "latitude", "longitude") if field not in attrs}
                if missing:
                    raise serializers.ValidationError(missing)
        elif "place_token" in attrs or attrs.get("place_id") not in (None, self.instance.place_id):
            raise serializers.ValidationError({"place_id": "Save a new bookmark to change the linked place."})
        elif self.instance.place_id:
            if "place_id" in attrs and attrs["place_id"] is None:
                if not {"latitude", "longitude"}.issubset(attrs):
                    raise serializers.ValidationError({"place_id": "Provide coordinates for the custom pin."})
            elif any(attrs.get(field, getattr(self.instance, field)) != getattr(self.instance, field)
                     for field in ("latitude", "longitude")):
                raise serializers.ValidationError({"place_id": "A linked bookmark uses the place's coordinates."})
        linked = bool(attrs.get("place_id", getattr(self.instance, "place_id", None)) or "place_token" in attrs)
        if linked:
            if "use_custom_place_icon" not in attrs and (
                self.instance is None or ("icon_key" in attrs and attrs["icon_key"] != self.instance.icon_key)
            ):
                attrs["use_custom_place_icon"] = attrs.get("icon_key", DEFAULT_ICON["key"]) != DEFAULT_ICON["key"]
        elif self.instance and self.instance.place_id:
            attrs["use_custom_place_icon"] = False
        else:
            attrs.pop("use_custom_place_icon", None)
        return attrs


class ItemCreateSerializer(ItemWriteSerializer):
    id = serializers.UUIDField(required=False)
    entity_id = serializers.UUIDField(required=False)
    kind = serializers.ChoiceField(choices=Item.Kind.values, default=Item.Kind.PLACE)


class ItemScopeSerializer(serializers.Serializer):
    handle = serializers.CharField(max_length=150, required=False)
    entity_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if "handle" in attrs and "entity_id" in attrs:
            raise serializers.ValidationError("Choose either a handle or an entity_id.")
        return attrs


class ItemListSerializer(ItemScopeSerializer):
    scope = serializers.ChoiceField(choices=("mine", "shared"), required=False)
    q = serializers.CharField(max_length=120, allow_blank=True, required=False)

    def validate(self, attrs):
        super().validate(attrs)
        if "scope" in attrs and ("handle" in attrs or "entity_id" in attrs):
            raise serializers.ValidationError("Choose either a scope or a map owner.")
        return attrs


class ItemSourcesSerializer(serializers.Serializer):
    q = serializers.CharField(max_length=120, allow_blank=True, default="")
    can_create = serializers.BooleanField(required=False)
