from core.models import Variable


VARIABLE_KEY = "map_place_types"
DEFAULT_RANGES = {
    "country": (True, 1, 7),
    "state": (True, 4, 10),
    "county": (True, 7, 12),
    "city": (True, 8, 14),
    "district": (True, 11, 16),
    "suburb": (True, 12, 17),
    "postcode": (True, 12, 16),
    "street": (False, 14, 25),
    "building": (True, 15, 25),
    "amenity": (True, 14, 25),
    "unknown": (True, 14, 25),
}


def parse_place_display(value):
    if not isinstance(value, dict) or value.keys() - DEFAULT_RANGES.keys():
        raise ValueError("Enter Place display rules keyed by Place type.")
    rules = DEFAULT_RANGES.copy()
    for type_name, rule in value.items():
        if not isinstance(rule, dict) or rule.keys() - {"is_active", "min_zoom", "max_zoom"}:
            raise ValueError(f"{type_name} supports is_active, min_zoom, and max_zoom.")
        active, minimum, maximum = rules[type_name]
        active = rule.get("is_active", active)
        minimum = rule.get("min_zoom", minimum)
        maximum = rule.get("max_zoom", maximum)
        if type(active) is not bool:
            raise ValueError(f"{type_name}.is_active must be true or false.")
        if (
            type(minimum) not in (int, float)
            or type(maximum) not in (int, float)
            or not 0 <= minimum <= maximum <= 25
        ):
            raise ValueError(f"{type_name} requires 0 <= min_zoom <= max_zoom <= 25.")
        rules[type_name] = (active, minimum, maximum)
    return rules


def visible_place_types(zoom):
    value = Variable.objects.filter(pk=VARIABLE_KEY).values_list("value", flat=True).first()
    try:
        rules = parse_place_display(value if value is not None else {})
    except ValueError:
        rules = DEFAULT_RANGES
    return [name for name, (active, minimum, maximum) in rules.items()
            if active and minimum <= zoom <= maximum]
