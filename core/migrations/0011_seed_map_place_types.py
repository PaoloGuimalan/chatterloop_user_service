from django.db import migrations


RANGES = {
    "country": (True, 1, 7),
    "state": (True, 4, 10),
    "county": (True, 7, 12),
    "city": (True, 8, 14),
    "district": (True, 11, 16),
    "suburb": (True, 12, 17),
    "postcode": (True, 12, 16),
    "street": (False, 14, 25),
    "building": (True, 15, 25),
    "amenity": (True, 14, 25),
    "unknown": (True, 14, 25),
}


def seed_place_types(apps, schema_editor):
    variables = apps.get_model("core", "Variable").objects.using(schema_editor.connection.alias)
    variables.get_or_create(key="map_place_types", defaults={
        "description": "Shared Place pin visibility by type. Zoom limits are inclusive.",
        "value": {
            name: {"is_active": active, "min_zoom": minimum, "max_zoom": maximum}
            for name, (active, minimum, maximum) in RANGES.items()
        },
    })


class Migration(migrations.Migration):
    dependencies = [("core", "0010_seed_map_pin_icons")]
    operations = [migrations.RunPython(seed_place_types, migrations.RunPython.noop)]
