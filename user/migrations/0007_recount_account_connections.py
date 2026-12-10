from django.db import migrations, models


def recount_connections(apps, schema_editor):
    Account = apps.get_model("user", "Account")
    Connection = apps.get_model("entity", "Connection")
    quote = schema_editor.quote_name
    account_table = quote(Account._meta.db_table)
    connection_table = quote(Connection._meta.db_table)

    # UNION collapses the two mirrored rows and any older duplicate pairs.
    schema_editor.execute(f"""
        WITH accepted_edges AS (
            SELECT action_by_id, involved_entity_id
            FROM {connection_table}
            WHERE status AND type = 'single' AND action_by_id <> involved_entity_id
        ), counterparts AS (
            SELECT action_by_id AS entity_id, involved_entity_id AS counterpart_id
            FROM accepted_edges
            UNION
            SELECT involved_entity_id, action_by_id FROM accepted_edges
        ), counts AS (
            SELECT entity_id, COUNT(*) AS total FROM counterparts GROUP BY entity_id
        )
        UPDATE {account_table}
        SET connection_count = COALESCE(
            (SELECT total FROM counts WHERE counts.entity_id = {account_table}.entity_id), 0
        )
    """)


class Migration(migrations.Migration):
    dependencies = [
        ("entity", "0008_alter_connection_table_alter_follow_table"),
        ("user", "0006_delete_block_report"),
    ]

    operations = [
        migrations.RunPython(recount_connections, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="account",
            constraint=models.CheckConstraint(
                condition=models.Q(connection_count__gte=0),
                name="account_connection_count_nonnegative",
            ),
        ),
    ]
