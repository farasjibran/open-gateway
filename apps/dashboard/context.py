"""Template context shared by every console page."""

from __future__ import annotations

from django.http import HttpRequest
from django.urls import reverse


def _nav(current: str) -> list[dict[str, object]]:
    items = [
        ("overview", "Overview", "/"),
        ("accounts", "Accounts", "/accounts/"),
        ("keys", "Client keys", "/client-keys/"),
        ("routing", "Routing", "/routing/"),
        ("calls", "Call history", "/calls/"),
        ("analysis", "Analysis", "/analysis/"),
    ]
    return [
        {
            "key": key,
            "label": label,
            "href": href,
            "current": key == current,
        }
        for key, label, href in items
    ]


def navigation(request: HttpRequest) -> dict[str, object]:
    """Nav links, current section and the health URL used by the header status dot."""
    resolver = getattr(request, "resolver_match", None)
    current = ""
    if resolver and resolver.url_name:
        current = str(resolver.url_name).split(":")[-1]
        current = {
            "account_detail": "accounts",
            "call_history": "calls",
        }.get(current, current)
    return {
        "nav_items": _nav(current),
        "current_section": current,
        "health_url": reverse("proxy-messages-health"),
    }