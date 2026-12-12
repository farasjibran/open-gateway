"""``manage.py refresh_cli_versions``: look up the newest published CLI releases.

The Codex catalog is gated by the client generation it is asked with, so a version that
went stale hides the models the plan does include. The gateway learns the version from
real traffic, but an account that has never relayed a CLI request has nothing to learn
from, so the newest published release is looked up as well.

The lookup is a network call, so it runs here in the scheduled work and not in the relay
path. The answer is cached for ``GATEWAY_CLI_VERSION_TTL_SECONDS``, so running this
often costs nothing.
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.gateway import clientversion


class Command(BaseCommand):
    help = "Look up the newest published Claude Code and Codex releases (run hourly)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--timeout",
            type=float,
            default=clientversion.DEFAULT_LOOKUP_TIMEOUT,
            help="Seconds to wait for the registry before giving up.",
        )

    def handle(self, *args, **options) -> None:
        if not settings.GATEWAY_CLI_VERSION_ENABLED:
            self.stdout.write("cli version lookup disabled (GATEWAY_CLI_VERSION_ENABLED=false)")
            return
        found = clientversion.refresh_published_versions(timeout=options["timeout"])
        if not found:
            self.stdout.write(
                self.style.WARNING(
                    "no release found; the configured "
                    "GATEWAY_CHATGPT_CLIENT_VERSION stays in use"
                )
            )
            return
        for package, version in sorted(found.items()):
            self.stdout.write(f"{package} {version}")
