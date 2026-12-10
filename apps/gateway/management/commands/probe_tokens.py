"""``manage.py probe_tokens``: refresh quota windows with a minimal upstream request."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.gateway import probe
from apps.gateway.models import Provider


class Command(BaseCommand):
    help = "Probe active accounts for their 5h/7d quota windows (run every 15 minutes)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--all",
            action="store_true",
            dest="all_accounts",
            help="Force-refresh every account instead of only the missing/stale ones.",
        )
        parser.add_argument("--provider", choices=list(Provider.values), default=None)
        parser.add_argument("--timeout", type=float, default=None)

    def handle(self, *args, **options) -> None:
        if not settings.GATEWAY_PROBE_ENABLED and not options["all_accounts"]:
            self.stdout.write("probe disabled (GATEWAY_PROBE_ENABLED=false)")
            return
        summary = probe.probe_pool(
            options["provider"],
            only_missing=not options["all_accounts"],
            timeout=options["timeout"],
        )
        for result in summary["results"]:
            marker = self.style.SUCCESS("ok") if result["ok"] else self.style.ERROR("fail")
            self.stdout.write(
                f"[{marker}] {result['provider']} {result['account_name']} "
                f"HTTP {result['status_code']} {result['detail']}"
            )
        self.stdout.write(
            f"probed={summary['probed']} ok={summary['ok']} failed={summary['failed']}"
        )