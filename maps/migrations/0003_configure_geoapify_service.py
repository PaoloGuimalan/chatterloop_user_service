from django.db import migrations, models


def add_geoapify_service(apps, schema_editor):
    service = apps.get_model("maps", "Service")
    services = service.objects.using(schema_editor.connection.alias)
    services.get_or_create(
        name="Geoapify",
        defaults={
            "key": "",
            "is_default": not services.filter(is_default=True).exists(),
            "is_active": True,
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ("maps", "0002_service"),
    ]

    operations = [
        migrations.AlterField(
            model_name="service",
            name="key",
            field=models.CharField(
                blank=True,
                default="",
                help_text="API key for this provider.",
                max_length=128,
            ),
        ),
        migrations.RunPython(add_geoapify_service, migrations.RunPython.noop),
    ]
