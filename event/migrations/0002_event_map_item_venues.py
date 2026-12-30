import django.db.models.deletion
from django.db import migrations, models


def preserve_venues_on_delete(apps, schema_editor):
    updates = """
        UPDATE event_series SET map_item_id = NULL,
            pin_latitude = CASE WHEN place_id IS NULL THEN OLD.latitude END,
            pin_longitude = CASE WHEN place_id IS NULL THEN OLD.longitude END,
            venue_label = COALESCE(NULLIF(venue_label, ''), OLD.name),
            venue_address = COALESCE(NULLIF(venue_address, ''), OLD.address)
        WHERE map_item_id = OLD.id;

        UPDATE event_occurrence_override SET map_item_override_id = NULL,
            pin_latitude_override = CASE WHEN place_override_id IS NULL THEN OLD.latitude END,
            pin_longitude_override = CASE WHEN place_override_id IS NULL THEN OLD.longitude END,
            venue_label_override = COALESCE(NULLIF(venue_label_override, ''), OLD.name),
            venue_address_override = COALESCE(NULLIF(venue_address_override, ''), OLD.address)
        WHERE map_item_override_id = OLD.id;
    """
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"""
            CREATE FUNCTION event_preserve_map_item_venue() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                {updates}
                RETURN OLD;
            END;
            $$;
        """)
        schema_editor.execute("""
            CREATE TRIGGER event_preserve_map_item_venue
            BEFORE DELETE ON map_item FOR EACH ROW
            EXECUTE FUNCTION event_preserve_map_item_venue();
        """)
    elif schema_editor.connection.vendor == "sqlite":
        schema_editor.execute(f"""
            CREATE TRIGGER event_preserve_map_item_venue
            BEFORE DELETE ON map_item FOR EACH ROW
            BEGIN
                {updates}
            END;
        """)


def remove_venue_trigger(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("DROP TRIGGER IF EXISTS event_preserve_map_item_venue ON map_item;")
        schema_editor.execute("DROP FUNCTION IF EXISTS event_preserve_map_item_venue();")
    elif schema_editor.connection.vendor == "sqlite":
        schema_editor.execute("DROP TRIGGER IF EXISTS event_preserve_map_item_venue;")


class Migration(migrations.Migration):
    dependencies = [("event", "0001_initial"), ("maps", "0009_map_item_place_icon")]

    operations = [
        migrations.AddField(
            model_name="series", name="map_item",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="events", to="maps.item"),
        ),
        migrations.AddField(
            model_name="occurrenceoverride", name="map_item_override",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="event_overrides", to="maps.item"),
        ),
        migrations.RemoveConstraint(model_name="series", name="event_valid_venue"),
        migrations.RemoveConstraint(model_name="occurrenceoverride", name="event_valid_override_venue"),
        migrations.AddConstraint(
            model_name="series",
            constraint=models.CheckConstraint(name="event_valid_venue", condition=(
                models.Q(pin_latitude__isnull=True, pin_longitude__isnull=True) | models.Q(
                    place__isnull=True, map_item__isnull=True, pin_latitude__isnull=False, pin_longitude__isnull=False,
                    pin_latitude__range=(-90, 90), pin_longitude__range=(-180, 180),
                )
            )),
        ),
        migrations.AddConstraint(
            model_name="occurrenceoverride",
            constraint=models.CheckConstraint(name="event_valid_override_venue", condition=(
                models.Q(pin_latitude_override__isnull=True, pin_longitude_override__isnull=True) | models.Q(
                    place_override__isnull=True, map_item_override__isnull=True,
                    pin_latitude_override__isnull=False, pin_longitude_override__isnull=False,
                    pin_latitude_override__range=(-90, 90), pin_longitude_override__range=(-180, 180),
                )
            )),
        ),
        migrations.RunPython(preserve_venues_on_delete, remove_venue_trigger),
    ]
