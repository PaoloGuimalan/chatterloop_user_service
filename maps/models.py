from django.core.exceptions import ValidationError
from django.db import models


def validate_map_style(style):
    if (
        not isinstance(style, dict)
        or style.get("version") != 8
        or not isinstance(style.get("sources"), dict)
        or not isinstance(style.get("layers"), list)
        or any(
            not isinstance(layer, dict)
            or not isinstance(layer.get("id"), str)
            or not isinstance(layer.get("type"), str)
            for layer in style["layers"]
        )
    ):
        raise ValidationError("Enter a MapLibre style v8 JSON object.")


class Theme(models.Model):
    name = models.CharField(max_length=128)
    description = models.TextField()
    light_style = models.JSONField(validators=[validate_map_style])
    dark_style = models.JSONField(validators=[validate_map_style])

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class Service(models.Model):
    name = models.CharField(max_length=128, unique=True)
    key = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="API key for this provider.",
    )
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("is_default",),
                condition=models.Q(is_default=True),
                name="maps_service_single_default",
            ),
        ]

    def __str__(self):
        return self.name
