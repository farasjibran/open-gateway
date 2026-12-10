"""Fill a throwaway database with believable demo data for the README screenshots.

Run against a scratch database only: it creates a superuser and fake accounts.

    DATABASE_URL=sqlite:////tmp/og-demo.sqlite3 python -m tools.seed_demo
"""

from __future__ import annotations

import os
from datetime import timedelta

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.contrib.auth.models import User  # noqa: E402
from django.utils import timezone  # noqa: E402

from apps.gateway import crypto, tokens  # noqa: E402
from apps.gateway.models import (  # noqa: E402
    AuthType,
    GatewayApiKey,
    HealthStatus,
    ProxyCall,
    UpstreamAccount,
)


def account(name: str, provider: str, token: str, latency: int) -> UpstreamAccount:
    return UpstreamAccount.objects.create(
        provider=provider,
        name=name,
        auth_type=AuthType.OAUTH if provider == "anthropic" else AuthType.CHATGPT_OAUTH,
        encrypted_token=crypto.encrypt(token),
        token_fingerprint=tokens.fingerprint(token),
        token_label=tokens.label(token),
        priority=100,
        health_status=HealthStatus.HEALTHY,
        health_checked_at=timezone.now() - timedelta(minutes=1),
        health_latency_ms=latency,
        health_detail="",
        created_at=timezone.now() - timedelta(days=9),
    )


def main() -> None:
    User.objects.create_superuser("demo", "demo@example.test", "demo-pass-2026")

    claude = account(
        "laptop-claude", "anthropic", "sk-ant-oat01-DEMOTOKEN00000000-000000000", 610
    )
    chatgpt = account(
        "ci-chatgpt", "openai", "eyJhbGciOiJIUzI1NiJ9.DEMOTOKENPAYLOAD.signature", 905
    )

    for name, purpose, active in [
        ("laptop", "claude_code", True),
        ("hermes", "openai_agent", False),
        ("ci-bot", "both", False),
        ("pi-agent", "openai_agent", False),
    ]:
        key = GatewayApiKey.objects.create(
            name=name,
            owner_email="ops@example.test",
            token_prefix="gw_demo",
            token_hash=f"demohash{name}",
            purpose=purpose,
        )
        if not active:
            key.is_active = False
            key.revoked_at = timezone.now() - timedelta(days=2)
            key.save()

    now = timezone.now()
    mix = [
        ("claude-sonnet-5-5", "anthropic", 200),
        ("claude-opus-5-5", "anthropic", 200),
        ("gpt-6-luna", "openai", 200),
        ("gpt-6-luna", "openai", 200),
        ("claude-haiku-4-5", "anthropic", 429),
    ]
    first_key = GatewayApiKey.objects.first()
    for index, (model, provider, code) in enumerate(mix * 4):
        acct = claude if provider == "anthropic" else chatgpt
        ProxyCall.objects.create(
            client_key=first_key,
            client_label="ops@example.test",
            account=acct,
            provider=provider,
            token_fingerprint=acct.token_fingerprint,
            token_label=acct.token_label,
            endpoint="messages" if provider == "anthropic" else "responses",
            model=model,
            effort="medium",
            stream=True,
            input_tokens=1200 + index * 40,
            output_tokens=80 + index * 7,
            status_code=code,
            duration_ms=1100 + index * 130,
            created_at=now - timedelta(minutes=index * 7),
        )
    print(
        f"demo siap: {ProxyCall.objects.count()} calls, "
        f"{UpstreamAccount.objects.count()} akun, {GatewayApiKey.objects.count()} key"
    )


if __name__ == "__main__":
    main()
