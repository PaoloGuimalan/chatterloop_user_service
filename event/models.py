from django.db import models
from django.db.models import F, Q


class Series(models.Model):
    class Access(models.TextChoices):
        PUBLIC = "public", "Public"
        PRIVATE = "private", "Private"
        ONLY_ME = "only_me", "Only me"

    class Repeat(models.TextChoices):
        NONE = "none", "Does not repeat"
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    class Format(models.TextChoices):
        IN_PERSON = "in_person", "In person"
        ONLINE = "online", "Online"
        HYBRID = "hybrid", "Hybrid"

    class Announcement(models.TextChoices):
        NONE = "none", "None"
        PENDING = "pending", "Pending"
        PUBLISHED = "published", "Published"

    realm = models.OneToOneField("community.Realm", primary_key=True, on_delete=models.CASCADE, related_name="event_series")
    host_entity = models.ForeignKey("entity.Entity", on_delete=models.PROTECT, related_name="hosted_events")
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True, default="")
    access = models.CharField(max_length=10, choices=Access.choices, default=Access.PUBLIC)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    time_zone = models.CharField(max_length=128)
    repeat_frequency = models.CharField(max_length=8, choices=Repeat.choices, default=Repeat.NONE)
    repeat_weekdays = models.JSONField(default=list, blank=True)
    place = models.ForeignKey("maps.Place", null=True, blank=True, on_delete=models.PROTECT, related_name="events")
    # The map_item deletion trigger preserves the last venue for ORM and SQL deletes.
    map_item = models.ForeignKey("maps.Item", null=True, blank=True, on_delete=models.DO_NOTHING, related_name="events")
    pin_latitude = models.FloatField(null=True, blank=True)
    pin_longitude = models.FloatField(null=True, blank=True)
    venue_label = models.CharField(max_length=250, blank=True, default="")
    venue_address = models.CharField(max_length=500, blank=True, default="")
    venue_instructions = models.TextField(blank=True, default="")
    meeting_format = models.CharField(max_length=10, choices=Format.choices, null=True, blank=True)
    external_meeting_url = models.URLField(max_length=1000, null=True, blank=True)
    announcement_audience = models.CharField(max_length=16, null=True, blank=True)
    announcement_status = models.CharField(max_length=12, choices=Announcement.choices, default=Announcement.NONE)
    announcement_reference = models.CharField(max_length=150, null=True, blank=True)
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    next_reminder_at = models.DateTimeField(null=True, blank=True)
    next_reminder_slot = models.DateField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "event_series"
        indexes = [
            models.Index(fields=["next_reminder_at", "realm"], condition=Q(next_reminder_at__isnull=False), name="event_due_reminder_idx"),
            models.Index(fields=["host_entity", "starts_at"], name="event_host_starts_idx"),
            models.Index(fields=["pin_latitude", "pin_longitude"], condition=Q(pin_latitude__isnull=False), name="event_pin_coords_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="event_valid_time_range"),
            models.CheckConstraint(condition=Q(access__in=("public", "private", "only_me")), name="event_known_access"),
            models.CheckConstraint(condition=Q(repeat_frequency__in=("none", "daily", "weekly")), name="event_known_frequency"),
            models.CheckConstraint(condition=Q(pin_latitude__isnull=True, pin_longitude__isnull=True) | Q(
                place__isnull=True, map_item__isnull=True, pin_latitude__isnull=False, pin_longitude__isnull=False,
                pin_latitude__range=(-90, 90), pin_longitude__range=(-180, 180),
            ), name="event_valid_venue"),
            models.CheckConstraint(condition=Q(next_reminder_at__isnull=True, next_reminder_slot__isnull=True)
                | Q(next_reminder_at__isnull=False, next_reminder_slot__isnull=False), name="event_reminder_pair"),
        ]


class OccurrenceOverride(models.Model):
    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name="overrides")
    original_local_date = models.DateField()
    canceled_at = models.DateTimeField(null=True, blank=True)
    starts_at_override = models.DateTimeField(null=True, blank=True)
    ends_at_override = models.DateTimeField(null=True, blank=True)
    time_zone_override = models.CharField(max_length=128, null=True, blank=True)
    title_override = models.CharField(max_length=160, null=True, blank=True)
    description_override = models.TextField(null=True, blank=True)
    override_venue = models.BooleanField(default=False)
    place_override = models.ForeignKey("maps.Place", null=True, blank=True, on_delete=models.PROTECT, related_name="event_overrides")
    map_item_override = models.ForeignKey("maps.Item", null=True, blank=True, on_delete=models.DO_NOTHING, related_name="event_overrides")
    pin_latitude_override = models.FloatField(null=True, blank=True)
    pin_longitude_override = models.FloatField(null=True, blank=True)
    venue_label_override = models.CharField(max_length=250, null=True, blank=True)
    venue_address_override = models.CharField(max_length=500, null=True, blank=True)
    venue_instructions_override = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "event_occurrence_override"
        indexes = [models.Index(fields=["series", "starts_at_override"], name="event_override_starts_idx")]
        constraints = [
            models.UniqueConstraint(fields=["series", "original_local_date"], name="event_unique_override_slot"),
            models.CheckConstraint(condition=Q(starts_at_override__isnull=True, ends_at_override__isnull=True) | Q(
                starts_at_override__isnull=False, ends_at_override__isnull=False, ends_at_override__gt=F("starts_at_override"),
            ), name="event_valid_override_time"),
            models.CheckConstraint(condition=Q(pin_latitude_override__isnull=True, pin_longitude_override__isnull=True) | Q(
                place_override__isnull=True, map_item_override__isnull=True,
                pin_latitude_override__isnull=False, pin_longitude_override__isnull=False,
                pin_latitude_override__range=(-90, 90), pin_longitude_override__range=(-180, 180),
            ), name="event_valid_override_venue"),
        ]
