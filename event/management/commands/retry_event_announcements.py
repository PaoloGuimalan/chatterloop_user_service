from django.core.management.base import BaseCommand

from event.announcements import publish_announcement
from event.feature import enabled
from event.models import Series


class Command(BaseCommand):
    help = "Requeue pending event announcements after a broker interruption."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        if not enabled():
            self.stdout.write("Calendar is disabled.")
            return
        rows = Series.objects.filter(announcement_status=Series.Announcement.PENDING).order_by("created_at").values_list("pk", flat=True)
        if not options["apply"]:
            self.stdout.write(f"{rows.count()} event announcements pending.")
            return
        count = sum(publish_announcement(series_id) for series_id in rows.iterator())
        self.stdout.write(f"Requeued {count} event announcements.")
