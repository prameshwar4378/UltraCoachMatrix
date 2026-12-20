from django.core.management.base import BaseCommand

from permissions.service import backfill_institute_rbac
from super_admin.models import Institute


class Command(BaseCommand):
    help = "Idempotently seed starter DynamicRole templates and backfill UserAccessProfile records for existing institutes."

    def add_arguments(self, parser):
        parser.add_argument(
            "--institute",
            dest="institute_code",
            help="Optional Institute code/slug to restrict synchronization to one school.",
        )

    def handle(self, *args, **options):
        code = (options.get("institute_code") or "").strip()
        institutes = Institute.objects.all().order_by("pk")
        if code:
            institutes = institutes.filter(code__iexact=code)

        total_institutes = 0
        total_roles = 0
        total_users = 0
        for institute in institutes:
            summary = backfill_institute_rbac(institute)
            total_institutes += 1
            total_roles += summary["roles_created"]
            total_users += summary["users_linked"]
            self.stdout.write(
                f"[{institute.code}] roles_created={summary['roles_created']}, users_linked={summary['users_linked']}"
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Synchronized {total_institutes} institute(s): created {total_roles} starter role(s), linked {total_users} user access profile(s)."
            )
        )
