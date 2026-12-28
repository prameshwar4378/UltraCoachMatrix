"""Send at most 1 due scheduled WhatsApp message per institute (respecting random anti-ban gap)."""

from django.core.management.base import BaseCommand
from django.utils import timezone

from whatsapp_bridge.services import dispatch_scheduled_whatsapp_messages


class Command(BaseCommand):
    help = "Dispatch due scheduled automatic WhatsApp messages (1 per institute per run)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--institute",
            type=int,
            dest="institute_id",
            help="Limit dispatching to a single institute ID.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview messages that would be sent now without calling WhatsApp Bridge.",
        )

    def handle(self, *args, **options):
        summary = dispatch_scheduled_whatsapp_messages(
            institute_id=options.get("institute_id"),
            dry_run=bool(options.get("dry_run")),
        )
        prefix = "[DRY RUN] " if options.get("dry_run") else ""
        for item in summary["would_send"]:
            when = timezone.localtime(item["scheduled_for"]).strftime("%Y-%m-%d %H:%M:%S")
            self.stdout.write(
                f"{prefix}would send log={item['log_id']} inst={item['institute_id']} "
                f"phone={item['phone']} scheduled={when}"
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Dispatch complete: checked={summary['checked']} sent={summary['sent']} "
                f"retried_offline={summary['retried_offline']} failed={summary['failed']} "
                f"expired={summary['expired']} throttled={summary['throttled']}"
            )
        )
