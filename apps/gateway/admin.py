"""Django admin registration.

The operator console at ``/`` is the primary UI. This admin exists for emergency
edits and for read-only inspection of audit rows.
"""

from __future__ import annotations

from django.contrib import admin

from .models import GatewayApiKey, ProxyCall, RoutingConfig, TokenSnapshot, UpstreamAccount


@admin.register(GatewayApiKey)
class GatewayApiKeyAdmin(admin.ModelAdmin):
    list_display = ("name", "owner_email", "token_prefix", "is_active", "last_used_at", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "owner_email", "token_prefix")
    readonly_fields = ("token_hash", "token_prefix", "created_at", "last_used_at")


@admin.register(UpstreamAccount)
class UpstreamAccountAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "provider",
        "auth_type",
        "priority",
        "weight",
        "is_active",
        "token_label",
        "created_at",
    )
    list_filter = ("provider", "auth_type", "is_active")
    search_fields = ("name", "token_label", "token_fingerprint", "notes")
    readonly_fields = ("token_fingerprint", "token_label", "created_at", "updated_at")


@admin.register(RoutingConfig)
class RoutingConfigAdmin(admin.ModelAdmin):
    list_display = ("id", "strategy", "updated_at")


@admin.register(ProxyCall)
class ProxyCallAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "provider",
        "client_label",
        "account",
        "model",
        "effort",
        "status_code",
        "duration_ms",
        "input_tokens",
        "output_tokens",
    )
    list_filter = ("provider", "status_code", "model", "effort", "stream")
    search_fields = ("client_label", "token_label", "model", "error")
    date_hierarchy = "created_at"

    def has_add_permission(self, request) -> bool:
        return False


@admin.register(TokenSnapshot)
class TokenSnapshotAdmin(admin.ModelAdmin):
    list_display = (
        "captured_at",
        "provider",
        "token_email",
        "calls",
        "is_cooling",
        "limit_5h_usage_pct",
        "limit_weekly_usage_pct",
    )
    list_filter = ("provider", "is_cooling")
    date_hierarchy = "captured_at"

    def has_add_permission(self, request) -> bool:
        return False