"""Isolated review/role tests; never imports production settings or clients."""

from community.offline_test_settings import *  # noqa: F403

MIGRATION_MODULES = {app.rsplit(".", 1)[-1]: None for app in (
    "core", "entity", "user", "community", "bot", "interests", "diary", "newsfeed", "maps",
)}
ROOT_URLCONF = __name__
urlpatterns = []
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
