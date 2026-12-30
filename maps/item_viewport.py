"""Viewport limits and point-in-footprint filtering for map items."""

import json
import math

from django.db.models import Case, F, FloatField, Q, When
from django.db.models.functions import Greatest, Least, Ln, Radians, Tan
from django.db.models.lookups import GreaterThanOrEqual
from rest_framework import serializers

from .serializers import _finite_coordinate


MIN_ZOOM = 12
MAX_VIEWPORT_SPAN = 2.0  # Longitude and Mercator latitude degrees.
MAX_VIEWPORT_ITEMS = 100
_MERCATOR_LATITUDE = 85.05112878


def point_key(latitude, longitude):
    return round(latitude, 6), round(longitude, 6)


def _project_latitude(latitude):
    clamped = min(_MERCATOR_LATITUDE, max(-_MERCATOR_LATITUDE, latitude))
    return math.degrees(math.asinh(math.tan(math.radians(clamped))))


def _viewport_edges(value, bounds):
    try:
        points = json.loads(value)
    except ValueError as exc:
        raise serializers.ValidationError("Send a JSON array of [longitude, latitude] vertices.") from exc
    if isinstance(points, list) and len(points) > 3 and points[0] == points[-1]:
        points.pop()
    if not isinstance(points, list) or not 3 <= len(points) <= 8:
        raise serializers.ValidationError("The viewport footprint needs 3–8 vertices.")

    west, east, south, north = (bounds[key] for key in ("west", "east", "south", "north"))
    wraps = west > east
    unwrapped_east = east + 360 if wraps else east
    projected = []
    for point in points:
        if not isinstance(point, list) or len(point) != 2:
            raise serializers.ValidationError("A vertex must contain longitude and latitude.")
        longitude, latitude = point
        if (
            type(longitude) not in (int, float) or not -180 <= longitude <= 180
            or type(latitude) not in (int, float) or not south <= latitude <= north
        ):
            raise serializers.ValidationError("Each vertex must be within the viewport bounds.")
        if wraps and longitude < west:
            longitude += 360
        if not west <= longitude <= unwrapped_east:
            raise serializers.ValidationError("Each vertex must be within the viewport bounds.")
        projected.append((longitude, _project_latitude(latitude)))

    if len(set(projected)) != len(projected):
        raise serializers.ValidationError("Footprint vertices must be distinct.")
    edges = []
    for first, second in zip(projected, projected[1:] + projected[:1]):
        x, y = first
        dx, dy = second[0] - x, second[1] - y
        length = math.hypot(dx, dy)
        a, b = -dy / length, dx / length
        edges.append((a, b, a * x + b * y))

    # A map viewport projects to a convex polygon on the ground. Either
    # winding is accepted; all vertices must be on the same side of each edge.
    epsilon = 1e-9
    side = [a * x + b * y - c for a, b, c in edges for x, y in projected]
    if min(side) >= -epsilon and max(side) > epsilon:
        return edges
    if max(side) <= epsilon and min(side) < -epsilon:
        return [(-a, -b, -c) for a, b, c in edges]
    raise serializers.ValidationError("Send the vertices of a convex footprint in perimeter order.")


class ItemViewportSerializer(serializers.Serializer):
    west = serializers.FloatField(min_value=-180, max_value=180, validators=[_finite_coordinate])
    east = serializers.FloatField(min_value=-180, max_value=180, validators=[_finite_coordinate])
    south = serializers.FloatField(min_value=-90, max_value=90, validators=[_finite_coordinate])
    north = serializers.FloatField(min_value=-90, max_value=90, validators=[_finite_coordinate])
    zoom = serializers.FloatField(min_value=0, max_value=25, validators=[_finite_coordinate])
    footprint = serializers.CharField(required=False, max_length=2048)

    def validate(self, attrs):
        west, east, south, north = (attrs[key] for key in ("west", "east", "south", "north"))
        width = east - west if west <= east else east + 360 - west
        if width <= 0 or south >= north:
            raise serializers.ValidationError({"bounds": "Send a viewport with positive width and height."})
        height = _project_latitude(north) - _project_latitude(south)
        attrs["include_other_items"] = (
            attrs["zoom"] >= MIN_ZOOM and 0 < height <= MAX_VIEWPORT_SPAN and width <= MAX_VIEWPORT_SPAN
        )
        if "footprint" in attrs:
            try:
                attrs["edges"] = _viewport_edges(attrs.pop("footprint"), attrs)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"footprint": exc.detail}) from exc
        return attrs


def items_in_viewport(items, viewport):
    west, east = viewport["west"], viewport["east"]
    wraps = west > east
    longitude_filter = (
        Q(longitude__gte=west) | Q(longitude__lte=east)
        if wraps else Q(longitude__range=(west, east))
    )
    items = items.filter(longitude_filter, latitude__range=(viewport["south"], viewport["north"]))
    if not viewport.get("edges"):
        return items

    longitude = Case(
        When(longitude__lt=west, then=F("longitude") + 360),
        default=F("longitude"), output_field=FloatField(),
    ) if wraps else F("longitude")
    clamped = Greatest(-_MERCATOR_LATITUDE, Least(_MERCATOR_LATITUDE, F("latitude")))
    latitude = Ln(Tan(Radians(clamped) / 2 + math.pi / 4)) * (180 / math.pi)
    return items.filter(*[
        GreaterThanOrEqual(longitude * a + latitude * b, c - 1e-9)
        for a, b, c in viewport["edges"]
    ])
