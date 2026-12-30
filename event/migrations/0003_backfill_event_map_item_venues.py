from django.db import migrations
from django.db.models import F, Q


def venue_rows(apps, database):
    series = apps.get_model("event", "Series").objects.using(database).select_related("realm", "place", "map_item")
    overrides = apps.get_model("event", "OccurrenceOverride").objects.using(database).select_related(
        "series__realm", "place_override", "map_item_override",
    )
    return ((series, ""), (overrides.filter(override_venue=True), "_override"))


def backfill_map_item_venues(apps, schema_editor):
    database = schema_editor.connection.alias
    items = apps.get_model("maps", "Item").objects.using(database)
    members = apps.get_model("community", "Member").objects.using(database)
    for rows, suffix in venue_rows(apps, database):
        rows = rows.filter(**{f"map_item{suffix}__isnull": True}).exclude(**{f"venue_label{suffix}": ""})
        for row in rows.iterator(chunk_size=200):
            series = row.series if suffix else row
            label = getattr(row, f"venue_label{suffix}")
            address = getattr(row, f"venue_address{suffix}") or ""
            place = getattr(row, f"place{suffix}")
            lat = getattr(row, f"pin_latitude{suffix}")
            lng = getattr(row, f"pin_longitude{suffix}")
            if not label:
                continue
            if place:
                # A direct Place selection can carry the catalogue label and address.
                if label.strip() == place.name.strip() and (not address or address.strip() == place.address.strip()):
                    continue
                location = {"place_id": place.pk}
            else:
                # Direct pins carry this generic label and have no source item ID.
                if label.strip().casefold() == "dropped pin" or lat is None or lng is None:
                    continue
                location = {"place__isnull": True, "latitude": lat, "longitude": lng}

            creator = series.realm.created_by_id
            communities = members.filter(entity_id=creator, realm__type="community", role__realm_id=F("realm_id"),
                realm__is_active=True, realm__deletion_requested_at__isnull=True)
            managers = communities.filter(role__is_default=True, role__code__in=("owner", "admin"))
            visible = (Q(entity_id=creator)
                | Q(entity_id__in=managers.values("realm__entity_id"))
                | Q(audience="members", entity_id__in=communities.values("realm__entity_id")))
            matches = list(items.filter(visible, name=label, address=address, created_at__lte=row.updated_at,
                **location).order_by("pk").values_list("pk", flat=True)[:2])
            if len(matches) == 1:
                rows.filter(pk=row.pk).update(**{
                    f"map_item{suffix}_id": matches[0],
                    f"pin_latitude{suffix}": None, f"pin_longitude{suffix}": None,
                    f"venue_label{suffix}": "", f"venue_address{suffix}": "",
                })


def restore_venue_snapshots(apps, schema_editor):
    for rows, suffix in venue_rows(apps, schema_editor.connection.alias):
        rows = rows.filter(**{f"map_item{suffix}__isnull": False})
        for row in rows.iterator(chunk_size=200):
            item = getattr(row, f"map_item{suffix}")
            place_id = getattr(row, f"place{suffix}_id")
            rows.filter(pk=row.pk).update(**{
                f"map_item{suffix}_id": None,
                f"pin_latitude{suffix}": None if place_id else item.latitude,
                f"pin_longitude{suffix}": None if place_id else item.longitude,
                f"venue_label{suffix}": getattr(row, f"venue_label{suffix}") or item.name,
                f"venue_address{suffix}": getattr(row, f"venue_address{suffix}") or item.address,
            })


class Migration(migrations.Migration):
    dependencies = [("event", "0002_event_map_item_venues")]

    operations = [migrations.RunPython(backfill_map_item_venues, restore_venue_snapshots)]
