from django.db import migrations


def seed_features(apps, schema_editor):
    Variable = apps.get_model("core", "Variable")
    variables = Variable.objects.using(schema_editor.connection.alias)
    row, created = variables.select_for_update().get_or_create(
        key="features",
        defaults={
            "value": {"mobile_map_feed": {"enable": False}},
            "description": "Runtime rollout settings by feature",
        },
    )
    if not created and isinstance(row.value, dict) and "mobile_map_feed" not in row.value:
        row.value = {**row.value, "mobile_map_feed": {"enable": False}}
        row.save(update_fields=["value", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [("core", "0008_seed_scene_upload_limits")]
    operations = [migrations.RunPython(seed_features, migrations.RunPython.noop)]
