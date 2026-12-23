import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_seed_map_pin_icons"),
        ("entity", "0032_community_map_item_permission"),
        ("maps", "0003_configure_geoapify_service"),
    ]

    operations = [
        migrations.CreateModel(
            name="Item",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("kind", models.CharField(choices=[("place", "Place")], default="place", max_length=16)),
                ("name", models.CharField(max_length=120)),
                ("description", models.CharField(blank=True, default="", max_length=1000)),
                ("address", models.CharField(blank=True, default="", max_length=500)),
                ("latitude", models.FloatField()),
                ("longitude", models.FloatField()),
                ("icon_key", models.SlugField(default="pin", max_length=64)),
                ("audience", models.CharField(
                    choices=[("private", "Only me"), ("connections", "Connections"), ("members", "Members")],
                    default="private", max_length=16,
                )),
                ("ranking_score", models.FloatField(default=0.0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("entity", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="map_items", to="entity.entity",
                )),
            ],
            options={
                "db_table": "map_item",
                "indexes": [
                    models.Index(fields=["entity", "-created_at", "id"], name="map_item_owner_created_idx"),
                    models.Index(fields=["latitude", "longitude"], name="map_item_coordinates_idx"),
                ],
                "constraints": [
                    models.CheckConstraint(condition=models.Q(latitude__range=(-90, 90)), name="map_item_valid_latitude"),
                    models.CheckConstraint(condition=models.Q(longitude__range=(-180, 180)), name="map_item_valid_longitude"),
                    models.CheckConstraint(condition=models.Q(kind__in=("place",)), name="map_item_known_kind"),
                    models.CheckConstraint(
                        condition=models.Q(audience__in=("private", "connections", "members")),
                        name="map_item_known_audience",
                    ),
                ],
            },
        ),
    ]
