from itertools import islice

from django.db import migrations


def seed_permission(apps, schema_editor):
    alias = schema_editor.connection.alias
    catalog = apps.get_model("entity", "PermissionCatalogEntry").objects.using(alias)
    roles = apps.get_model("entity", "Role").objects.using(alias)
    grants = apps.get_model("entity", "RolePermission").objects.using(alias)
    realm_types = apps.get_model("community", "Type").objects.using(alias)
    permission, _ = catalog.get_or_create(
        code="realm.map.item.create",
        defaults={
            "scope": "realm",
            "is_active": True,
            "name": "Create map items",
            "description": "Save places to the community map.",
        },
    )
    if permission.scope != "realm":
        raise ValueError("realm.map.item.create has an incompatible scope.")
    community, _ = realm_types.get_or_create(code="community")
    permission.realm_types.set([community])
    admins = roles.filter(realm__type="community", code="admin", is_default=True)
    pending_ids = admins.values_list("pk", flat=True).iterator(chunk_size=1000)
    while batch := list(islice(pending_ids, 1000)):
        grants.bulk_create(
            [grants.model(role_id=role_id, permission_id=permission.pk) for role_id in batch],
            ignore_conflicts=True,
        )

    # Historical models do not send the permission catalog's live invalidation
    # signals. Owners inherit this active capability through the resolver.
    from entity.services.permission_catalog_cache import invalidate_catalog_cache, invalidate_role_matrix_cache

    def refresh_permission_caches():
        invalidate_catalog_cache()
        for realm_id in admins.values_list("realm_id", flat=True).iterator(chunk_size=1000):
            invalidate_role_matrix_cache(realm_id)

    schema_editor.connection.on_commit(refresh_permission_caches)


class Migration(migrations.Migration):
    dependencies = [("entity", "0031_mobile_map_feed_permission")]
    operations = [migrations.RunPython(seed_permission, migrations.RunPython.noop)]
