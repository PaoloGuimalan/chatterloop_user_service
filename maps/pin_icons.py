import re

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


VARIABLE_KEY = "map_pin_icons"
DEFAULT_ICON = {
    "key": "pin", "label": "Pin", "glyph": "location_on",
    "image_url": None, "sort_order": 0, "is_active": True,
}
_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_GLYPH = re.compile(r"[a-z][a-z0-9_]{0,63}")
_HTTPS_URL = URLValidator(schemes=["https"])


def parse_pin_icons(value):
    rows = value.get("icons") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("Provide an icons array with 1–100 entries.")
    icons = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each pin icon must be an object.")
        key, label = row.get("key"), row.get("label")
        glyph, image_url = row.get("glyph"), row.get("image_url")
        order, active = row.get("sort_order", 0), row.get("is_active", True)
        if not isinstance(key, str) or not _KEY.fullmatch(key) or key in icons:
            raise ValueError("Each icon needs a unique lowercase key of up to 64 characters.")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 60:
            raise ValueError(f"Icon {key} needs a label of up to 60 characters.")
        if glyph is not None and (not isinstance(glyph, str) or not _GLYPH.fullmatch(glyph)):
            raise ValueError(f"Icon {key} has an invalid Material icon name.")
        if image_url is not None:
            if not isinstance(image_url, str) or len(image_url) > 500:
                raise ValueError(f"Icon {key} needs an HTTPS image URL of up to 500 characters.")
            try:
                _HTTPS_URL(image_url)
            except ValidationError as exc:
                raise ValueError(f"Icon {key} needs a valid HTTPS image URL.") from exc
        if glyph is None and image_url is None:
            raise ValueError(f"Icon {key} needs a glyph or HTTPS image URL.")
        if type(order) is not int or not 0 <= order <= 10000 or type(active) is not bool:
            raise ValueError(f"Icon {key} needs a valid sort_order and is_active value.")
        icons[key] = {
            "key": key, "label": label.strip(), "glyph": glyph, "image_url": image_url,
            "sort_order": order, "is_active": active,
        }
    if not icons.get("pin", {}).get("is_active"):
        raise ValueError("Keep an active icon with key pin.")
    return dict(sorted(icons.items(), key=lambda pair: (pair[1]["sort_order"], pair[0])))


def get_pin_icons():
    from core.models import Variable

    value = Variable.objects.filter(pk=VARIABLE_KEY).values_list("value", flat=True).first()
    try:
        return parse_pin_icons(value)
    except ValueError:
        return {DEFAULT_ICON["key"]: DEFAULT_ICON}
