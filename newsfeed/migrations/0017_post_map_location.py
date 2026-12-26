import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('maps', '0007_place'),
        ('newsfeed', '0016_post_approval'),
    ]

    operations = [
        migrations.AddField(
            model_name='post',
            name='map_latitude',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='post',
            name='map_longitude',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='post',
            name='map_place',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='posts', to='maps.place'),
        ),
        migrations.AddIndex(
            model_name='post',
            index=models.Index(condition=models.Q(('map_latitude__isnull', False)), fields=['map_latitude', 'map_longitude'], name='post_map_coordinates_idx'),
        ),
        migrations.AddConstraint(
            model_name='post',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('map_latitude__isnull', True), ('map_longitude__isnull', True)), models.Q(('map_latitude__isnull', False), ('map_latitude__range', (-90, 90)), ('map_longitude__isnull', False), ('map_longitude__range', (-180, 180)), ('map_place__isnull', True)), _connector='OR'), name='post_valid_map_location'),
        ),
    ]
