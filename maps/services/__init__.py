from ..models import Service
from .errors import MapsServiceError
from .geoapify import GeoapifyService


DEFAULT_DIRECTIONS_MODE = GeoapifyService.default_directions_mode
DIRECTIONS_MODES = GeoapifyService.directions_modes
DIRECTIONS_AVOIDANCE_MODES = GeoapifyService.avoidance_modes


def get_maps_service():
    key = Service.objects.filter(
        name=GeoapifyService.name, is_default=True, is_active=True,
    ).values_list("key", flat=True).first()
    key = (key or "").strip()
    if not key:
        raise MapsServiceError("unavailable", "The map service is not configured.", 503)
    return GeoapifyService(key)
