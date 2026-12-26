from django.db import migrations


def cap_community_pin_priority(apps, schema_editor):
    Item = apps.get_model("maps", "Item")
    Item.objects.using(schema_editor.connection.alias).filter(
        entity__realms__type="community",
        priority="main",
    ).update(priority="high")


class Migration(migrations.Migration):
    dependencies = [("maps", "0005_item_priority")]

    operations = [
        migrations.RunPython(cap_community_pin_priority, migrations.RunPython.noop),
    ]
