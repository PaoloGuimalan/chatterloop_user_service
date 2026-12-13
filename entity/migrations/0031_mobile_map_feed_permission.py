from django.db import migrations


def seed_permission(apps, schema_editor):
    Catalog = apps.get_model("entity", "PermissionCatalogEntry")
    Catalog.objects.using(schema_editor.connection.alias).get_or_create(
        code="map.feed.mobile.access",
        defaults={
            "name": "Access mobile Map",
            "description": "Open the Map tab in the mobile app.",
            "scope": "global",
            "is_active": True,
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0009_seed_features"),
        ("entity", "0030_realm_lifecycle_permissions"),
    ]
    operations = [migrations.RunPython(seed_permission, migrations.RunPython.noop)]
