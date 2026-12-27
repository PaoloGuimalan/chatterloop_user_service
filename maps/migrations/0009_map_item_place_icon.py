from django.db import migrations, models


def backfill_custom_icons(apps, schema_editor):
    items = apps.get_model("maps", "Item").objects.using(schema_editor.connection.alias)
    items.filter(place_id__isnull=False).exclude(icon_key="pin").update(use_custom_place_icon=True)


class Migration(migrations.Migration):
    dependencies = [("maps", "0008_place_type")]
    operations = [
        migrations.AddField(
            model_name="item",
            name="use_custom_place_icon",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(backfill_custom_icons, migrations.RunPython.noop),
    ]
