"""``manage.py check_health``: prove each account still works, one request per account."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.gateway import health
from apps.gateway.models import HealthStatus, Provider

MARKERS = {
    HealthStatus.HEALTHY: "SUCCESS",
    HealthStatus.LIMITED: "WARNING",
    HealthStatus.MISCONFIGURED: "WARNING",
    HealthStatus.UNHEALTHY: "ERROR",
}


class Command(BaseCommand):
    help = "Verify every active account with one minimal upstream request (run every 10 minutes)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--all",
            action="store_true",
            dest="all_accounts",
            help="Check every account instead of only the ones with a stale verdict.",
        )
        parser.add_argument("--provider", choices=list(Provider.values), default=None)
        parser.add_argument("--timeout", type=float, default=None)

    def handle(self, *args, **options) -> None:
        if not settings.GATEWAY_HEALTH_ENABLED:
            self.stdout.write("health check disabled (GATEWAY_HEALTH_ENABLED=false)")
            return
        summary = health.check_pool(
            options["provider"],
            stale_only=not options["all_accounts"],
            timeout=options["timeout"],
        )
        for result in summary["results"]:
            marker = getattr(self.style, MARKERS.get(result["health_status"], "NOTICE"))(
                result["health_status"]
            )
            self.stdout.write(
                f"[{marker}] {result['provider']} {result['account_name']} "
                f"HTTP {result['status_code']} {result['latency_ms']}ms {result['detail']}"
            )
        self.stdout.write(
            f"checked={summary['checked']} healthy={summary['healthy']} "
            f"limited={summary['limited']} misconfigured={summary['misconfigured']} "
            f"unhealthy={summary['unhealthy']}"
        )