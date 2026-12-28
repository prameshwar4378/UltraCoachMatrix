"""Idempotently ensure WHATSAPP_BRIDGE_* settings exist in root .env for local & production."""

import secrets
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Ensure WHATSAPP_BRIDGE_URL and a matching random WHATSAPP_BRIDGE_API_KEY exist in .env."

    def add_arguments(self, parser):
        parser.add_argument(
            "--port",
            type=int,
            default=3100,
            help="Port for the local WhatsApp Bridge sidecar (default: 3100).",
        )

    def handle(self, *args, **options):
        env_path = Path(settings.BASE_DIR) / ".env"
        port = int(options["port"] or 3100)

        existing_lines = []
        existing_keys = {}
        if env_path.exists():
            existing_lines = env_path.read_text(encoding="utf-8").splitlines()
            for idx, raw in enumerate(existing_lines):
                stripped = raw.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                existing_keys[k.strip()] = (idx, v.strip().strip('"').strip("'"))

        defaults = {
            "WHATSAPP_BRIDGE_URL": f"http://127.0.0.1:{port}",
            "WHATSAPP_BRIDGE_API_KEY": secrets.token_urlsafe(32),
            "WHATSAPP_BRIDGE_TIMEOUT": "10",
            "WHATSAPP_RUN_SYNC": "false",
        }

        updated_keys = []
        lines = list(existing_lines)
        for key, value in defaults.items():
            if key in existing_keys:
                idx, cur_val = existing_keys[key]
                if not cur_val and key == "WHATSAPP_BRIDGE_API_KEY":
                    lines[idx] = f"{key}={value}"
                    updated_keys.append(key)
            else:
                if lines and lines[-1].strip() != "" and not updated_keys:
                    lines.append("")
                    lines.append("# WhatsApp Bridge (shared automatically by Django and Node sidecar)")
                lines.append(f"{key}={value}")
                updated_keys.append(key)

        if updated_keys:
            env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.stdout.write(
                self.style.SUCCESS(
                    f"Updated {env_path.name} with: {', '.join(updated_keys)}. "
                    "Restart Django once so it loads the new values."
                )
            )
            self.stdout.write("ENV_UPDATED=1")
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"{env_path.name} already has WHATSAPP_BRIDGE_* configured. No changes made."
                )
            )
            self.stdout.write("ENV_UPDATED=0")
