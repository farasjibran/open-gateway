"""``manage.py snapshot_tokens``: materialise account state into ``token_snapshot``."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.gateway import snapshots


class Command(BaseCommand):
    help = "Write one token_snapshot row per active account (run every 5 minutes)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--force",
            action="store_true",
            help="Run even when GATEWAY_SNAPSHOT_ENABLED is false.",
        )

    def handle(self, *args, **options) -> None:
        if not settings.GATEWAY_SNAPSHOT_ENABLED and not options["force"]:
            self.stdout.write("snapshot disabled (GATEWAY_SNAPSHOT_ENABLED=false)")
            return
        created = snapshots.take_snapshot()
        self.stdout.write(self.style.SUCCESS(f"token_snapshot rows written: {created}"))