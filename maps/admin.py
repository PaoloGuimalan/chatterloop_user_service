from django import forms
from django.contrib import admin

from .models import Service, Theme


@admin.register(Theme)
class ThemeAdmin(admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name", "description")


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
