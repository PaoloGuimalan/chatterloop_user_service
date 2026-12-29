from django.db import migrations


def seed_calendar(apps, schema_editor):
    values = apps.get_model("core", "Variable").objects.using(schema_editor.connection.alias)
    row, _ = values.select_for_update().get_or_create(key="features", defaults={
        "value": {}, "description": "Runtime rollout settings by feature",
    })
    if isinstance(row.value, dict) and "calendar" not in row.value:
        row.value = {**row.value, "calendar": {"enable": False}}
        row.save(update_fields=["value", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [("core", "0011_seed_map_place_types")]
    operations = [migrations.RunPython(seed_calendar, migrations.RunPython.noop)]
