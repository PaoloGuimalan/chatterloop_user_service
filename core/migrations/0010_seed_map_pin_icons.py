from django.db import migrations


ICONS = (
    ("pin", "Pin", "location_on"),
    ("star", "Star", "star"),
    ("home", "Home", "home"),
    ("cafe", "Café", "local_cafe"),
    ("parking", "Parking", "local_parking"),
    ("park", "Park", "park"),
    ("work", "Work", "work"),
    ("restaurant", "Restaurant", "restaurant"),
    ("shop", "Shop", "storefront"),
    ("trail", "Trail", "hiking"),
)


def seed_icons(apps, schema_editor):
    variables = apps.get_model("core", "Variable").objects.using(schema_editor.connection.alias)
    variables.get_or_create(key="map_pin_icons", defaults={
        "description": "Artwork and availability for map item icons. Retire icons by setting is_active to false.",
        "value": {"icons": [
            {"key": key, "label": label, "glyph": glyph, "sort_order": index, "is_active": True}
            for index, (key, label, glyph) in enumerate(ICONS)
        ]},
    })


class Migration(migrations.Migration):
    dependencies = [("core", "0009_seed_features")]
    operations = [migrations.RunPython(seed_icons, migrations.RunPython.noop)]
