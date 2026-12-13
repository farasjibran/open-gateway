"""``manage.py refresh_chatgpt_tokens``: renew ChatGPT access tokens before they expire.

A ChatGPT subscription access token lives ten days. Past that the account answers 401,
and a pool full of dead accounts is a pool that serves nothing. So the token is renewed
before it expires, not after the failure.

The refresh token is what does the work. It is stored encrypted with the access token,
and the issuer rotates it on every refresh, so the new one replaces the old one here.
An account with no refresh token is left alone: the operator has to paste a fresh login
for it, which the console says.

The account rows are selected on this thread and the refreshes run on their own event
loop, because the ORM is synchronous and the request to the issuer is not.
"""

from __future__ import annotations

import asyncio

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.gateway import chatgpt
from apps.gateway.accounts import refresh_account_token
from apps.gateway.models import AuthType, Provider, UpstreamAccount


def _needs_refresh(account: UpstreamAccount, now: float) -> bool:
    """True when the account's access token is expired or about to expire."""
    if not account.encrypted_refresh_token:
        return False
    expires_at = account.token_expires_at
    if expires_at is None:
        # No known expiry: refresh it, because an unknown expiry is an expired token
        # waiting to happen, and the cost is one request to the issuer.
        return True
    remaining = expires_at.timestamp() - now
    return remaining <= chatgpt.REFRESH_WINDOW_SECONDS


async def _refresh_one(account: UpstreamAccount) -> tuple[str, str]:
    """Refresh one account. Returns ``(name, detail)``."""
    try:
        await refresh_account_token(account)
    except Exception as exc:  # noqa: BLE001 - one failure must not stop the run
        return account.name, str(exc)
    return account.name, "refreshed"


class Command(BaseCommand):
    help = "Renew ChatGPT access tokens that are expired or about to expire."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--all",
            action="store_true",
            dest="all_accounts",
            help="Refresh every ChatGPT account, not only the ones about to expire.",
        )

    def handle(self, *args, **options) -> None:
        if not settings.GATEWAY_CHATGPT_REFRESH_ENABLED and not options["all_accounts"]:
            self.stdout.write("chatgpt refresh disabled (GATEWAY_CHATGPT_REFRESH_ENABLED=false)")
            return

        now = timezone.now().timestamp()
        accounts = [
            account
            for account in UpstreamAccount.objects.filter(
                provider=Provider.OPENAI,
                auth_type=AuthType.CHATGPT_OAUTH,
                is_active=True,
            )
            if options["all_accounts"] or _needs_refresh(account, now)
        ]
        if not accounts:
            self.stdout.write("no ChatGPT account needs a refresh")
            return

        results = asyncio.run(_refresh_all(accounts))
        refreshed = 0
        for name, detail in results:
            if detail == "refreshed":
                refreshed += 1
                self.stdout.write(f"[ok] {name} refreshed")
            else:
                self.stdout.write(self.style.ERROR(f"[fail] {name} {detail}"))
        self.stdout.write(f"refreshed={refreshed} of {len(results)}")


async def _refresh_all(accounts: list[UpstreamAccount]) -> list[tuple[str, str]]:
    """Refresh every account in one loop, so the issuer sees one request per account."""
    return [await _refresh_one(account) for account in accounts]
