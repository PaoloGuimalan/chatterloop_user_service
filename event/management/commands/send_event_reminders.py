from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from community.access import effective_realm_access
from event.access import reminder_recipients
from event.feature import enabled
from event.models import Series
from event.schedule import occurrence_for
from event.writes import reminder_pointer
from user_service.services.push import CHANNEL_ACTIVITY
from user_service.services.rabbitmq import Queues, RabbitMQClient


def dispatch(series_id, now, publish):
    with transaction.atomic():
        series = Series.objects.select_for_update(of=("self",), skip_locked=True).select_related("realm__parent").filter(
            pk=series_id, next_reminder_at__lte=now, canceled_at__isnull=True).first()
        if series is None:
            return False
        slot = series.next_reminder_slot
        override = series.overrides.filter(original_local_date=slot).first()
        occurrence = occurrence_for(series, slot, override)
        if not effective_realm_access(series.realm).allowed:
            series.next_reminder_at = series.next_reminder_slot = None
        elif occurrence is None or occurrence.canceled or occurrence.starts_at <= now:
            reminder_pointer(series, now)
        else:
            recipients = list(reminder_recipients(series))
            if recipients and not publish(Queues.SEND_PUSH, {
                "entity_ids": recipients,
                "channel": CHANNEL_ACTIVITY,
                "title": "Event reminder",
                "body": "An event on your calendar starts soon.",
                "tag": f"event-{series.pk}-{slot}",
                "os_rendered": True,
                "all_devices": True,
                "expires_at_unix": int(occurrence.starts_at.timestamp()),
                "data": {"type": "event_reminder", "route": f"/events/{series.pk}?occurrence={slot}",
                    "event_id": series.pk, "occurrence_id": str(slot)},
            }):
                return False
            reminder_pointer(series, now, after=occurrence.order)
        series.save(update_fields=["next_reminder_at", "next_reminder_slot"])
        return True


class Command(BaseCommand):
    help = "Select due event reminders. Schedule with --apply every 30 minutes."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--limit", type=int, default=500)

    def handle(self, *args, **options):
        if not enabled():
            self.stdout.write("Calendar is disabled.")
            return
        at = timezone.now()
        candidates = list(Series.objects.filter(next_reminder_at__lte=at, canceled_at__isnull=True)
            .order_by("next_reminder_at", "pk").values_list("pk", flat=True)[:max(1, min(options["limit"], 5000))])
        if not options["apply"]:
            self.stdout.write(f"{len(candidates)} event reminders due.")
            return
        count = sum(dispatch(series_id, at, RabbitMQClient.publish) for series_id in candidates)
        self.stdout.write(f"Advanced {count} of {len(candidates)} due reminder schedules.")
