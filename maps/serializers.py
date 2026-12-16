from math import isfinite

from rest_framework import serializers


def _finite_coordinate(value):
    if not isfinite(value):
        raise serializers.ValidationError("Coordinates must be finite numbers.")


class PlaceSearchSerializer(serializers.Serializer):
    q = serializers.CharField(max_length=250)
    limit = serializers.IntegerField(default=5, min_value=1, max_value=10)


class CoordinateSerializer(serializers.Serializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90, validators=[_finite_coordinate])
    longitude = serializers.FloatField(min_value=-180, max_value=180, validators=[_finite_coordinate])


class DirectionsSerializer(serializers.Serializer):
    origin = CoordinateSerializer()
    destination = CoordinateSerializer()
    purpose = serializers.ChoiceField(choices=("preview", "reroute"), default="preview")
