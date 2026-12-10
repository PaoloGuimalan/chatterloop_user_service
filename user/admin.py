from django.contrib import admin
from django.db import transaction

from .models import Account, Verification, Connection
from .services.connection_counts import lock_connection_accounts, update_connection_counts


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    readonly_fields = ("connection_count",)

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            if change:
                obj.save(update_fields=[*form.changed_data, "date_updated"])
            else:
                super().save_model(request, obj, form, change)
            if not change or "entity" in form.changed_data:
                accounts = lock_connection_accounts([obj.entity_id])
                update_connection_counts(accounts.values())


@admin.register(Connection)
class ConnectionAdmin(admin.ModelAdmin):
    @staticmethod
    def _participant_ids(queryset):
        return {
            side
            for pair in queryset.values_list("action_by_id", "involved_entity_id")
            for side in pair
        }

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            participant_ids = self._participant_ids(Connection.objects.filter(pk=obj.pk))
            participant_ids.update([obj.action_by_id, obj.involved_entity_id])
            accounts = lock_connection_accounts(participant_ids)
            super().save_model(request, obj, form, change)
            update_connection_counts(accounts.values())

    def delete_model(self, request, obj):
        self.delete_queryset(request, Connection.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            accounts = lock_connection_accounts(self._participant_ids(queryset))
            super().delete_queryset(request, queryset)
            update_connection_counts(accounts.values())

admin.site.register(Verification)
