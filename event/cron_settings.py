"""Load the event models and broker configuration without starting web services."""
from django.apps import AppConfig

from user_service.settings import *  # noqa: F403


class CronUserConfig(AppConfig):
    name = "user"
    default_auto_field = "django.db.models.BigAutoField"


INSTALLED_APPS = [
    "event.cron_settings.CronUserConfig" if app == "user" else app
    for app in INSTALLED_APPS if app != "django_cassandra_engine"  # noqa: F405
]
DATABASES = {"default": DATABASES["default"]}  # noqa: F405
