"""Database models for Open Gateway.

The spec in ``docs/`` describes a Claude-only pool (``claude_account``). Because the
same routing, cooldown, rate-limit and audit machinery serves both upstream
providers, accounts live in one table discriminated by ``provider``. Every column
from the spec is preserved; ``provider`` and ``base_url`` are the additions.
"""

from __future__ import annotations

import uuid

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q


class Provider(models.TextChoices):
    ANTHROPIC = "anthropic", "Anthropic (Claude)"
    OPENAI = "openai", "OpenAI (ChatGPT)"


class AuthType(models.TextChoices):
    OAUTH = "oauth", "OAuth subscription (sk-ant-oat...)"
    API_KEY = "api_key", "API key (sk-ant-api... / sk-...)"
    CHATGPT_OAUTH = "chatgpt_oauth", "ChatGPT subscription token"


class RoutingStrategy(models.TextChoices):
    PRIORITY_FAILOVER = "priority_failover", "Priority failover"
    ROUND_ROBIN = "round_robin", "Round robin"
    WEIGHTED_ROUND_ROBIN = "weighted_round_robin", "Weighted round robin"
    LEAST_UTILIZATION = "least_utilization", "Least utilization"
    STICKY_SESSION = "sticky_session", "Sticky session (prompt cache)"


class KeyPurpose(models.TextChoices):
    """What a client key is meant for.

    The two surfaces are not interchangeable in practice. Claude Code takes its endpoint
    from ``~/.claude/settings.json``, which wins over exported variables, so a hand written
    ``export ANTHROPIC_BASE_URL=...`` does not move it: that machine needs the installer
    (a profile plus a ``claude-gw`` wrapper). An OpenAI compatible agent (Hermes, pi,
    opencode, a script) reads plain environment variables and needs nothing else. The
    purpose records which of the two the operator had in mind, so the console can say the
    right thing instead of one blob of variables that works for half the callers.
    """

    CLAUDE_CODE = "claude_code", "Claude Code (installer)"
    OPENAI_AGENT = "openai_agent", "OpenAI-compatible agent (Hermes, pi, opencode)"
    BOTH = "both", "Both"


class HealthStatus(models.TextChoices):
    """Result of the last real request the gateway made to this account's upstream."""

    UNKNOWN = "unknown", "Never checked"
    HEALTHY = "healthy", "Healthy"
    LIMITED = "limited", "Quota limited"
    UNHEALTHY = "unhealthy", "Unhealthy"
    MISCONFIGURED = "misconfigured", "Probe model rejected"


class GatewayApiKey(models.Model):
    """Client credential for ``POST /api/v1/messages`` (and the OpenAI surface).

    Only ``sha256(raw_key)`` is stored. ``token_prefix`` exists purely so the UI can
    show an operator which key a row belongs to.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    owner_email = models.CharField(max_length=254, blank=True, default="", db_index=True)
    token_prefix = models.CharField(max_length=16)
    token_hash = models.CharField(max_length=64, unique=True)
    purpose = models.CharField(
        max_length=16, choices=KeyPurpose.choices, default=KeyPurpose.BOTH, db_index=True
    )
    is_active = models.BooleanField(default=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "client API key"

    def __str__(self) -> str:
        return f"{self.name} ({self.token_prefix})"


class UpstreamAccount(models.Model):
    """One pool member: a Claude account or a ChatGPT account."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=16, choices=Provider.choices, db_index=True)
    name = models.CharField(max_length=150)
    auth_type = models.CharField(max_length=16, choices=AuthType.choices)
    encrypted_token = models.TextField()
    token_fingerprint = models.CharField(max_length=16, unique=True)
    token_label = models.CharField(max_length=32)
    #: The ChatGPT refresh token, encrypted like the access token. A subscription access
    #: token lives ten days; the refresh token is what keeps the account alive past that.
    #: It is empty for every other credential kind, because only ChatGPT OAuth has one.
    encrypted_refresh_token = models.TextField(blank=True, default="")
    #: What the ChatGPT token says about the account. Kept next to the token so the
    #: console can tell two accounts in the same pool apart without a live call.
    chatgpt_account_id = models.CharField(max_length=64, blank=True, default="")
    chatgpt_email = models.CharField(max_length=254, blank=True, default="")
    chatgpt_plan_type = models.CharField(max_length=32, blank=True, default="")
    #: When the stored access token expires. The refresh runs before this, not after.
    token_expires_at = models.DateTimeField(null=True, blank=True)
    priority = models.IntegerField(default=100, db_index=True)
    weight = models.IntegerField(default=1, validators=[MinValueValidator(1)])
    is_active = models.BooleanField(default=True, db_index=True)
    base_url = models.CharField(max_length=255, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    health_status = models.CharField(
        max_length=16, choices=HealthStatus.choices, default=HealthStatus.UNKNOWN, db_index=True
    )
    health_checked_at = models.DateTimeField(null=True, blank=True)
    health_latency_ms = models.IntegerField(null=True, blank=True)
    health_detail = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["provider", "priority", "created_at"]
        constraints = [
            models.CheckConstraint(condition=Q(weight__gte=1), name="account_weight_gte_1"),
        ]
        indexes = [
            models.Index(fields=["provider", "is_active", "priority"]),
            models.Index(fields=["provider", "health_status"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_provider_display()}: {self.name}"


class RoutingConfig(models.Model):
    """Singleton row (``id = 1``) holding the active quota-sharing strategy."""

    id = models.SmallIntegerField(primary_key=True, default=1)
    strategy = models.CharField(
        max_length=32, choices=RoutingStrategy.choices, default=RoutingStrategy.PRIORITY_FAILOVER
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "routing config"

    def save(self, *args, **kwargs) -> None:
        self.id = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> RoutingConfig:
        config, _ = cls.objects.get_or_create(id=1)
        return config


class ProxyCall(models.Model):
    """One audit row per proxied request. Metadata only: no prompt or response text."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_key = models.ForeignKey(
        GatewayApiKey, null=True, blank=True, on_delete=models.SET_NULL, related_name="calls"
    )
    client_label = models.CharField(max_length=254, blank=True, default="")
    account = models.ForeignKey(
        UpstreamAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="calls"
    )
    provider = models.CharField(max_length=16, choices=Provider.choices, default=Provider.ANTHROPIC)
    token_fingerprint = models.CharField(max_length=16, blank=True, default="")
    token_label = models.CharField(max_length=32, blank=True, default="")
    endpoint = models.CharField(max_length=20, default="messages")
    model = models.CharField(max_length=100, blank=True, default="")
    effort = models.CharField(max_length=16, blank=True, default="")
    stream = models.BooleanField(default=False)
    input_tokens = models.IntegerField(null=True, blank=True)
    output_tokens = models.IntegerField(null=True, blank=True)
    status_code = models.IntegerField(default=0)
    duration_ms = models.IntegerField(default=0)
    error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["client_key", "-created_at"]),
            models.Index(fields=["model", "-created_at"]),
            models.Index(fields=["effort", "-created_at"]),
            models.Index(fields=["token_fingerprint", "-created_at"]),
            models.Index(fields=["provider", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.model} {self.status_code}"

    @property
    def is_ok(self) -> bool:
        return 200 <= self.status_code < 300


class TokenSnapshot(models.Model):
    """Time-series row per account per snapshot batch (quota trend charts)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    captured_at = models.DateTimeField(db_index=True)
    token_fingerprint = models.CharField(max_length=16, db_index=True)
    provider = models.CharField(max_length=16, choices=Provider.choices, default=Provider.ANTHROPIC)
    token_label = models.CharField(max_length=32, blank=True, default="")
    token_email = models.CharField(max_length=254, blank=True, default="")
    calls = models.IntegerField(default=0)
    input_tokens = models.BigIntegerField(default=0)
    output_tokens = models.BigIntegerField(default=0)
    errors = models.IntegerField(default=0)
    last_used = models.DateTimeField(null=True, blank=True)
    is_cooling = models.BooleanField(default=False)
    cooldown_until = models.DateTimeField(null=True, blank=True)
    switched_at = models.DateTimeField(null=True, blank=True)
    limit_5h_usage_pct = models.FloatField(null=True, blank=True)
    limit_5h_reset = models.DateTimeField(null=True, blank=True)
    limit_5h_status = models.CharField(max_length=32, blank=True, default="")
    # Length of the window upstream reported. A ChatGPT free plan reports 43200 minutes, and
    # without this the card would have to guess a label from the column it was stored in.
    limit_5h_window_minutes = models.PositiveIntegerField(null=True, blank=True)
    limit_weekly_usage_pct = models.FloatField(null=True, blank=True)
    limit_weekly_reset = models.DateTimeField(null=True, blank=True)
    limit_weekly_status = models.CharField(max_length=32, blank=True, default="")
    limit_weekly_window_minutes = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-captured_at"]
        indexes = [
            models.Index(fields=["token_fingerprint", "-captured_at"]),
            models.Index(fields=["-captured_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.token_fingerprint} @ {self.captured_at:%Y-%m-%d %H:%M}"