from django.db import migrations


DEFAULTS = {
    "moment": {"maxMB": 100, "maxSeconds": 120, "types": ["image/*", "video/mp4"]},
    "scene": {"maxMB": 250, "maxSeconds": 600, "types": ["video/mp4"]},
    "scene_poster": {"maxMB": 10, "types": ["image/jpeg", "image/png"]},
}


def seed(apps, schema_editor):
    Variable = apps.get_model("core", "Variable")
    row, _ = Variable.objects.using(schema_editor.connection.alias).select_for_update().get_or_create(
        key="upload_limits",
        defaults={"value": {}, "description": "Upload limits by feature, including maxSeconds for Moments and Scenes"},
    )
    current = row.value if isinstance(row.value, dict) else {}
    limits = dict(current)
    for feature, defaults in DEFAULTS.items():
        if feature not in current:
            limits[feature] = defaults
        elif isinstance(current[feature], dict):
            if feature == "moment":
                limits[feature] = {"maxSeconds": defaults["maxSeconds"], **current[feature]}
            else:
                limits[feature] = {**defaults, **current[feature]}

    if limits != current:
        row.value = limits
        row.save(update_fields=["value", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [("core", "0007_reserve_realm_review_path")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
