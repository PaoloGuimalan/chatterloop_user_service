from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from .models import Theme


def _style(name):
    return {"version": 8, "name": name, "sources": {}, "layers": []}


@override_settings(ROOT_URLCONF="maps.urls")
class ThemeCatalogTests(TestCase):
    def test_catalog_lists_metadata_and_detail_returns_both_styles(self):
        theme = Theme.objects.create(
            name="Test theme",
            description="Two variants.",
            light_style=_style("Day"),
            dark_style=_style("Night"),
        )
        client = APIClient()
        client.force_authenticate(user=SimpleNamespace(is_authenticated=True))
        summary = {"id": theme.pk, "name": theme.name, "description": theme.description}

        self.assertEqual(client.get(reverse("theme-list")).json(), [summary])
        detail_url = reverse("theme-detail", kwargs={"pk": theme.pk})
        self.assertEqual(client.get(detail_url).json(), {
            **summary, "light_style": theme.light_style, "dark_style": theme.dark_style,
        })
        self.assertEqual(client.post(reverse("theme-list"), {}).status_code, 405)

    def test_both_style_variants_are_required(self):
        theme = Theme(name="Test theme", description="One variant.", light_style=_style("Day"))
        with self.assertRaises(ValidationError) as error:
            theme.full_clean()
        self.assertIn("dark_style", error.exception.message_dict)
