from core.models import Variable


def enabled():
    value = Variable.objects.filter(key="features").values_list("value", flat=True).first()
    calendar = value.get("calendar") if isinstance(value, dict) else None
    return isinstance(calendar, dict) and calendar.get("enable") is True
