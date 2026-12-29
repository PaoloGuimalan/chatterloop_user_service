from django.db import migrations


def seed_event_permissions(apps, schema_editor):
    alias = schema_editor.connection.alias
    kinds = apps.get_model("community", "Type").objects.using(alias)
    catalog = apps.get_model("entity", "PermissionCatalogEntry").objects.using(alias)
    grants = apps.get_model("entity", "RolePermission").objects.using(alias)
    roles = apps.get_model("entity", "Role").objects.using(alias)
    event, _ = kinds.get_or_create(code="event")
    community, _ = kinds.get_or_create(code="community")
    permission, _ = catalog.get_or_create(
        code="realm.event.create",
        defaults={"scope": "realm", "name": "Create events", "description": "Create events for the community.", "is_active": True},
    )
    if permission.scope != "realm":
        raise ValueError("realm.event.create must have realm scope")
    permission.realm_types.add(community)
    for role_id in roles.filter(realm__type="community", code="admin", is_default=True).values_list("pk", flat=True).iterator():
        grants.get_or_create(role_id=role_id, permission_id=permission.pk)
    for code in ("realm.member.view", "realm.invite.create", "realm.invite.revoke", "realm.request.approve", "realm.request.decline"):
        entry = catalog.get(code=code, scope="realm")
        entry.realm_types.add(event)
    from entity.services.permission_catalog_cache import invalidate_catalog_cache
    schema_editor.connection.on_commit(invalidate_catalog_cache)


def remove_event_permissions(apps, schema_editor):
    alias = schema_editor.connection.alias
    apps.get_model("entity", "PermissionCatalogEntry").objects.using(alias).filter(code="realm.event.create").delete()
    apps.get_model("community", "Type").objects.using(alias).filter(code="event").delete()
    from entity.services.permission_catalog_cache import invalidate_catalog_cache
    schema_editor.connection.on_commit(invalidate_catalog_cache)


class Migration(migrations.Migration):
    dependencies = [
        ("entity", "0032_community_map_item_permission"),
        ("community", "0017_remove_type_community_type_known_code_and_more"),
    ]
    operations = [migrations.RunPython(seed_event_permissions, remove_event_permissions)]
