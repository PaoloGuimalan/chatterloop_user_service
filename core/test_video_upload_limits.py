from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock


class VideoUploadLimitsSeedTests(TestCase):
    def test_seed_merges_missing_values_without_replacing_overrides(self):
        seed = import_module("core.migrations.0008_seed_scene_upload_limits").seed
        row = SimpleNamespace(
            value={
                "post_media": {"maxMB": 80, "types": ["image/*"]},
                "moment": {"maxMB": 95, "types": ["video/mp4"]},
                "scene": {"maxSeconds": 540},
            },
            save=MagicMock(),
        )
        apps = MagicMock()
        query = apps.get_model.return_value.objects.using.return_value.select_for_update
        query.return_value.get_or_create.return_value = (row, False)
        editor = SimpleNamespace(connection=SimpleNamespace(alias="test"))

        seed(apps, editor)
        seed(apps, editor)

        self.assertEqual(row.value, {
            "post_media": {"maxMB": 80, "types": ["image/*"]},
            "moment": {"maxMB": 95, "maxSeconds": 120, "types": ["video/mp4"]},
            "scene": {"maxMB": 250, "maxSeconds": 540, "types": ["video/mp4"]},
            "scene_poster": {"maxMB": 10, "types": ["image/jpeg", "image/png"]},
        })
        row.save.assert_called_once_with(update_fields=["value", "updated_at"])
