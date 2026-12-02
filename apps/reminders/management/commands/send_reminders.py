from django.core.management.base import BaseCommand

from apps.reminders import service


class Command(BaseCommand):
    help = "Send the repeating reminders that are due now. Run from cron every few minutes."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, dry_run=False, **options):
        count = service.send_due(dry_run=dry_run)
        self.stdout.write(f"{'Would send' if dry_run else 'Sent'} {count} reminder(s).")
