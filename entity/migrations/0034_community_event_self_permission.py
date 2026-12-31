from django.db import migrations


def seed_host_permissions(apps, schema_editor):
    alias = schema_editor.connection.alias
    catalog = apps.get_model("entity", "PermissionCatalogEntry").objects.using(alias)
    roles = apps.get_model("entity", "Role").objects.using(alias)
    grants = apps.get_model("entity", "RolePermission").objects.using(alias)
    community = apps.get_model("community", "Type").objects.using(alias).get(code="community")

    catalog.filter(code="realm.event.create", scope="realm").update(
        name="Create events as the community",
        description="Create events hosted by the community.",
    )
    permission, _ = catalog.get_or_create(
        code="realm.event.create.self",
        defaults={
            "scope": "realm", "name": "Create events as yourself", "is_active": True,
            "description": "Host events in the community as your active profile or Page.",
        },
    )
    if permission.scope != "realm":
        raise ValueError("realm.event.create.self must have realm scope")
    permission.realm_types.add(community)
    # Owners have all active permissions applicable to their realm by design.
    for role_id in roles.filter(realm__type="community", code="admin", is_default=True).values_list("pk", flat=True).iterator():
        grants.get_or_create(role_id=role_id, permission_id=permission.pk)

    from entity.services.permission_catalog_cache import invalidate_catalog_cache
    schema_editor.connection.on_commit(invalidate_catalog_cache)


def remove_self_host_permission(apps, schema_editor):
    catalog = apps.get_model("entity", "PermissionCatalogEntry").objects.using(schema_editor.connection.alias)
    catalog.filter(code="realm.event.create.self", scope="realm").delete()
    catalog.filter(code="realm.event.create", scope="realm").update(
        name="Create events", description="Create events for the community.",
    )
    from entity.services.permission_catalog_cache import invalidate_catalog_cache
    schema_editor.connection.on_commit(invalidate_catalog_cache)


class Migration(migrations.Migration):
    dependencies = [("entity", "0033_community_event_permission")]
    operations = [migrations.RunPython(seed_host_permissions, remove_self_host_permission)]
