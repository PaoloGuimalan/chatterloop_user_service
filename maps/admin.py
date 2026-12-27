from django import forms
from django.contrib import admin
from django.db import transaction

from .models import Item, Place, Service, Theme


@admin.register(Theme)
class ThemeAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name", "description")


@admin.register(Place)
class PlaceAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "provider", "is_verified", "owner")
    list_filter = ("type", "is_verified")
    search_fields = ("name", "address", "external_id")
    readonly_fields = ("provider", "external_id", "is_verified", "owner")

    def has_add_permission(self, request):
        return False

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        changed = {"name", "type", "address", "latitude", "longitude"}.intersection(form.changed_data)
        if not changed:
            return
        obj.save(update_fields=changed)
        if {"latitude", "longitude"}.intersection(changed):
            Item.objects.filter(place=obj).update(latitude=obj.latitude, longitude=obj.longitude)


class ServiceForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = ("name", "key", "is_default", "is_active")
        widgets = {"key": forms.PasswordInput}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["key"] = ""
            self.fields["key"].help_text = "Leave blank to keep the saved API key."

    def clean_key(self):
        return self.cleaned_data["key"] or self.instance.key


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    form = ServiceForm
    list_display = ("name", "is_default", "is_active")
    list_filter = ("is_default", "is_active")
    search_fields = ("name",)
