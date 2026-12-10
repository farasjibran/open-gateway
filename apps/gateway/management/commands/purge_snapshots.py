"""``manage.py purge_snapshots``: retention for the quota time-series."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.gateway import snapshots


class Command(BaseCommand):
    help = "Delete token_snapshot rows older than the retention window (daily 01:30)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--days", type=int, default=None, help="Override GATEWAY_SNAPSHOT_RETENTION_DAYS."
        )

    def handle(self, *args, **options) -> None:
        days = options["days"] if options["days"] is not None else settings.GATEWAY_SNAPSHOT_RETENTION_DAYS
        deleted = snapshots.purge(retention_days=days)
        self.stdout.write(self.style.SUCCESS(f"token_snapshot rows deleted: {deleted} (retention {days}d)"))