from math import isfinite

from rest_framework import serializers

from .services import DEFAULT_DIRECTIONS_MODE, DIRECTIONS_AVOIDANCE_MODES, DIRECTIONS_MODES


def _finite_coordinate(value):
    if not isfinite(value):
        raise serializers.ValidationError("Coordinates must be finite numbers.")


class PlaceSearchSerializer(serializers.Serializer):
    q = serializers.CharField(max_length=250)
    limit = serializers.IntegerField(default=5, min_value=1, max_value=10)


class CoordinateSerializer(serializers.Serializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90, validators=[_finite_coordinate])
    longitude = serializers.FloatField(min_value=-180, max_value=180, validators=[_finite_coordinate])


class PlaceSelectionSerializer(CoordinateSerializer):
    latitude = serializers.FloatField(min_value=-90, max_value=90, validators=[_finite_coordinate], required=False)
    longitude = serializers.FloatField(min_value=-180, max_value=180, validators=[_finite_coordinate], required=False)
    place_id = serializers.UUIDField(required=False)
    place_token = serializers.CharField(required=False, max_length=4096)


class DirectionsSerializer(serializers.Serializer):
    origin = CoordinateSerializer()
    destination = CoordinateSerializer()
    purpose = serializers.ChoiceField(choices=("preview", "reroute"), default="preview")
    mode = serializers.ChoiceField(choices=DIRECTIONS_MODES, default=DEFAULT_DIRECTIONS_MODE)
    avoid = serializers.ListField(
        child=serializers.ChoiceField(choices=tuple(DIRECTIONS_AVOIDANCE_MODES)),
        default=list,
        max_length=len(DIRECTIONS_AVOIDANCE_MODES),
    )

    def validate(self, attrs):
        mode = attrs["mode"]
        avoid = list(dict.fromkeys(attrs["avoid"]))
        unsupported = [option for option in avoid if mode not in DIRECTIONS_AVOIDANCE_MODES[option]]
        if unsupported:
            raise serializers.ValidationError({
                "avoid": f"Unsupported for {mode}: {', '.join(unsupported)}.",
            })
        attrs["avoid"] = avoid
        return attrs
