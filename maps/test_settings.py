"""Standalone Map Items and routing tests, including the additive migrations."""

from entity.test_settings import *  # noqa: F403


INSTALLED_APPS = [*INSTALLED_APPS, "maps"]  # noqa: F405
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
