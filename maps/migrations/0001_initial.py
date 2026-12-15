import maps.models
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Theme",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=128)),
                ("description", models.TextField()),
                ("light_style", models.JSONField(validators=[maps.models.validate_map_style])),
                ("dark_style", models.JSONField(validators=[maps.models.validate_map_style])),
            ],
            options={"ordering": ("name", "pk")},
        ),
    ]
