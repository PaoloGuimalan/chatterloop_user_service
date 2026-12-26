"""Standalone Map Items and routing tests, including the additive migrations."""

from community.offline_test_settings import *  # noqa: F403


INSTALLED_APPS = [*INSTALLED_APPS, "notes"]  # noqa: F405
# Older newsfeed migrations contain PostgreSQL SQL. Sync those models from the
# current schema while running the actual Maps, permissions and seed migrations.
MIGRATION_MODULES = {app: None for app in ("newsfeed", "interests", "diary")}
ROOT_URLCONF = "maps.urls"
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "UNAUTHENTICATED_USER": None,
}
ALLOWED_HOSTS = ["testserver"]
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "loggers": {"entity.services.permission_catalog_cache": {"level": "ERROR"}},
}
