"""Queue today's automatic/manual WhatsApp birthday wishes with random anti-ban gaps."""

import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from whatsapp_bridge.services import queue_due_birthday_wishes


class Command(BaseCommand):
    help = "Queue daily WhatsApp birthday wishes per institute using staggered random gaps."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            dest="target_date",
            help="Target date in YYYY-MM-DD format (defaults to today in server timezone).",
        )
        parser.add_argument(
            "--institute",
            type=int,
            dest="institute_id",
            help="Limit queueing to a single institute ID.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Queue even if current time is before birthday_send_time or after the cutoff window.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview scheduled birthday wishes without saving queue records or sending messages.",
        )

    def handle(self, *args, **options):
        target_date = None
        raw_date = options.get("target_date")
        if raw_date:
            try:
                target_date = datetime.date.fromisoformat(raw_date)
            except ValueError as exc:
                raise CommandError(f"Invalid --date '{raw_date}'. Use YYYY-MM-DD.") from exc

        summary = queue_due_birthday_wishes(
            target_date=target_date,
            institute_id=options.get("institute_id"),
            force=bool(options.get("force")),
            dry_run=bool(options.get("dry_run")),
        )

        prefix = "[DRY RUN] " if options.get("dry_run") else ""
        for item in summary["plan"]:
            when = (
                timezone.localtime(item["scheduled_for"]).strftime("%Y-%m-%d %H:%M:%S")
                if item["scheduled_for"]
                else "MANUAL (no auto schedule)"
            )
            self.stdout.write(
                f"{prefix}inst={item['institute_id']} student={item['student_name']} "
                f"phone={item['phone']} template='{item['template_name']}' scheduled={when}"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Birthday queue complete: institutes={summary['institutes_checked']} "
                f"queued={summary['queued']} existing={summary['skipped_existing']} "
                f"cap_skipped={summary['skipped_cap']} errors={summary['errors']}"
            )
        )
