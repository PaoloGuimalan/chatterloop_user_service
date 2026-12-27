import uuid

from django.core.exceptions import ValidationError
from django.db import models


def validate_map_style(style):
    if (
        not isinstance(style, dict)
        or style.get("version") != 8
        or not isinstance(style.get("sources"), dict)
        or not isinstance(style.get("layers"), list)
        or any(
            not isinstance(layer, dict)
            or not isinstance(layer.get("id"), str)
            or not isinstance(layer.get("type"), str)
            for layer in style["layers"]
        )
    ):
        raise ValidationError("Enter a MapLibre style v8 JSON object.")


class Theme(models.Model):
    name = models.CharField(max_length=128)
    description = models.TextField()
    light_style = models.JSONField(validators=[validate_map_style])
    dark_style = models.JSONField(validators=[validate_map_style])

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class Service(models.Model):
    name = models.CharField(max_length=128, unique=True)
    key = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="API key for this provider.",
    )
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("is_default",),
                condition=models.Q(is_default=True),
                name="maps_service_single_default",
            ),
        ]

    def __str__(self):
        return self.name


class Place(models.Model):
    class Type(models.TextChoices):
        AMENITY = "amenity", "Establishment / POI"
        BUILDING = "building", "Building"
        STREET = "street", "Street"
        SUBURB = "suburb", "Suburb"
        DISTRICT = "district", "District"
        POSTCODE = "postcode", "Postcode"
        CITY = "city", "City"
        COUNTY = "county", "County"
        STATE = "state", "State / province"
        COUNTRY = "country", "Country"
        UNKNOWN = "unknown", "Unknown"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.SlugField(max_length=64)
    external_id = models.CharField(max_length=255)
    type = models.CharField(max_length=16, choices=Type.choices, default=Type.UNKNOWN)
    name = models.CharField(max_length=250)
    address = models.CharField(max_length=500, blank=True, default="")
    latitude = models.FloatField()
    longitude = models.FloatField()
    is_verified = models.BooleanField(default=False)
    owner = models.ForeignKey("entity.Entity", null=True, blank=True, on_delete=models.SET_NULL, related_name="owned_places")

    class Meta:
        db_table = "map_place"
        indexes = [
            models.Index(fields=("latitude", "longitude"), name="map_place_coordinates_idx"),
            models.Index(fields=("type", "latitude", "longitude"), name="map_place_type_coords_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=("provider", "external_id"), name="map_place_provider_id_unique"),
            models.CheckConstraint(condition=models.Q(latitude__range=(-90, 90)), name="map_place_valid_latitude"),
            models.CheckConstraint(condition=models.Q(longitude__range=(-180, 180)), name="map_place_valid_longitude"),
        ]

    def __str__(self):
        return self.name


class Item(models.Model):
    class Kind(models.TextChoices):
        PLACE = "place", "Place"

    class Audience(models.TextChoices):
        PRIVATE = "private", "Only me"
        CONNECTIONS = "connections", "Connections"
        MEMBERS = "members", "Members"

    class Priority(models.TextChoices):
        MAIN = "main", "Main"
        HIGH = "high", "High"
        SCHEDULED = "scheduled", "Scheduled"
        LOW = "low", "Low"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity = models.ForeignKey("entity.Entity", on_delete=models.CASCADE, related_name="map_items")
    place = models.ForeignKey(Place, null=True, blank=True, on_delete=models.PROTECT, related_name="items")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.PLACE)
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=1000, blank=True, default="")
    address = models.CharField(max_length=500, blank=True, default="")
    latitude = models.FloatField()
    longitude = models.FloatField()
    icon_key = models.SlugField(max_length=64, default="pin")
    use_custom_place_icon = models.BooleanField(default=False)
    priority = models.CharField(max_length=9, choices=Priority.choices, default=Priority.LOW)
    audience = models.CharField(max_length=16, choices=Audience.choices, default=Audience.PRIVATE)
    ranking_score = models.FloatField(default=0.0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "map_item"
        indexes = [
            models.Index(fields=("entity", "-created_at", "id"), name="map_item_owner_created_idx"),
            models.Index(fields=("latitude", "longitude"), name="map_item_coordinates_idx"),
            models.Index(fields=("entity", "id"), condition=models.Q(priority="main"), name="map_item_main_owner_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("entity", "place"), condition=models.Q(place__isnull=False), name="map_item_one_per_place",
            ),
            models.CheckConstraint(condition=models.Q(latitude__range=(-90, 90)), name="map_item_valid_latitude"),
            models.CheckConstraint(condition=models.Q(longitude__range=(-180, 180)), name="map_item_valid_longitude"),
            models.CheckConstraint(condition=models.Q(kind__in=("place",)), name="map_item_known_kind"),
            models.CheckConstraint(
                condition=models.Q(priority__in=("main", "high", "scheduled", "low")),
                name="map_item_known_priority",
            ),
            models.CheckConstraint(
                condition=models.Q(audience__in=("private", "connections", "members")),
                name="map_item_known_audience",
            ),
        ]

    def __str__(self):
        return self.name
