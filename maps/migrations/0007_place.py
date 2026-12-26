import django.db.models.deletion
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('entity', '0032_community_map_item_permission'),
        ('maps', '0006_cap_community_pin_priority'),
    ]

    operations = [
        migrations.CreateModel(
            name='Place',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('provider', models.SlugField(max_length=64)),
                ('external_id', models.CharField(max_length=255)),
                ('name', models.CharField(max_length=250)),
                ('address', models.CharField(blank=True, default='', max_length=500)),
                ('latitude', models.FloatField()),
                ('longitude', models.FloatField()),
                ('is_verified', models.BooleanField(default=False)),
                ('owner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='owned_places', to='entity.entity')),
            ],
            options={
                'db_table': 'map_place',
            },
        ),
        migrations.AddField(
            model_name='item',
            name='place',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='items', to='maps.place'),
        ),
        migrations.AddConstraint(
            model_name='item',
            constraint=models.UniqueConstraint(condition=models.Q(('place__isnull', False)), fields=('entity', 'place'), name='map_item_one_per_place'),
        ),
        migrations.AddIndex(
            model_name='place',
            index=models.Index(fields=['latitude', 'longitude'], name='map_place_coordinates_idx'),
        ),
        migrations.AddConstraint(
            model_name='place',
            constraint=models.UniqueConstraint(fields=('provider', 'external_id'), name='map_place_provider_id_unique'),
        ),
        migrations.AddConstraint(
            model_name='place',
            constraint=models.CheckConstraint(condition=models.Q(('latitude__range', (-90, 90))), name='map_place_valid_latitude'),
        ),
        migrations.AddConstraint(
            model_name='place',
            constraint=models.CheckConstraint(condition=models.Q(('longitude__range', (-180, 180))), name='map_place_valid_longitude'),
        ),
    ]
