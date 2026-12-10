"""``manage.py seed_accounts``: one-off import of the legacy ENV Claude pool."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.gateway import accounts


class Command(BaseCommand):
    help = (
        "Import LLM_PROXY_ANTHROPIC_KEYS / LLM_PROXY_ANTHROPIC_KEY_EMAILS into the "
        "account pool. Safe to re-run: tokens already present are skipped."
    )

    def handle(self, *args, **options) -> None:
        created = accounts.seed_from_environment()
        if created:
            self.stdout.write(self.style.SUCCESS(f"accounts imported: {created}"))
        else:
            self.stdout.write("no new account in the environment variables")