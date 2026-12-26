from django.db import migrations, models


def copy_live_locations(apps, schema_editor):
    alias = schema_editor.connection.alias
    MapView = apps.get_model("newsfeed", "MapView")
    Post = apps.get_model("newsfeed", "Post")
    locations = MapView.objects.using(alias).filter(status=True, latitude__range=(-90, 90), longitude__range=(-180, 180))
    for post_id, latitude, longitude in locations.values_list("post_id", "latitude", "longitude").iterator():
        Post.objects.using(alias).filter(pk=post_id, map_place__isnull=True, map_latitude__isnull=True).update(
            map_latitude=latitude, map_longitude=longitude,
        )


def restore_live_locations(apps, schema_editor):
    alias = schema_editor.connection.alias
    MapView = apps.get_model("newsfeed", "MapView")
    Post = apps.get_model("newsfeed", "Post")
    posts = Post.objects.using(alias).filter(
        models.Q(map_place__isnull=False) | models.Q(map_latitude__isnull=False),
    ).select_related("map_place")
    for post in posts.iterator():
        MapView.objects.using(alias).update_or_create(
            post_id=post.pk, defaults={
                "status": True,
                "latitude": post.map_place.latitude if post.map_place_id else post.map_latitude,
                "longitude": post.map_place.longitude if post.map_place_id else post.map_longitude,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("newsfeed", "0017_post_map_location")]
    operations = [
        migrations.RunPython(copy_live_locations, restore_live_locations),
        # The worker purge and legacy importer still use the physical table.
        migrations.SeparateDatabaseAndState(state_operations=[migrations.DeleteModel(name="MapView")]),
    ]
