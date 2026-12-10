"""Templatetags: number formatting and badge classes used across the console."""

from __future__ import annotations

from django import template
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def compact(value) -> str:
    """1200 -> 1.2k. Keeps table columns narrow without hiding the order of magnitude."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 10_000:
        return f"{number / 1000:.0f}k"
    if number >= 1000:
        return f"{number / 1000:.1f}k"
    if number == int(number):
        return f"{int(number)}"
    return f"{number:.1f}"


@register.filter
def duration_ms(value) -> str:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return "-"
    if ms >= 60_000:
        return f"{ms / 60_000:.1f}m"
    if ms >= 1000:
        return f"{ms / 1000:.1f}s"
    return f"{ms} ms"


@register.filter
def percent(value) -> str:
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return "-"


@register.filter
def dash(value) -> str:
    """An em dash is banned in copy; a plain hyphen stands in for an absent value."""
    if value in (None, "", 0):
        return "-"
    return str(value)


@register.filter
def lookup(mapping, key) -> object:
    """Read one key out of a dict.

    Django dropped its built-in ``get`` filter, and a template that has to ask "is this row
    deletable yet" needs a way to look a value up by a computed key. The key is stringified
    first: a template hands over a ``UUID`` instance, which would never match the string
    keys of the mapping.
    """
    if isinstance(mapping, dict):
        return mapping.get(str(key))
    return None


@register.filter
def status_class(status) -> str:
    """Badge tone suffix for an HTTP status or a derived limit status.

    Returns the tone only (``ok``/``warn``/``fail``/``neutral``) because templates spell
    the class as ``badge badge-{{ ... }}``.
    """
    text = str(status)
    if text in {"limit", "warning", "ok"}:
        return {"limit": "fail", "warning": "warn", "ok": "ok"}[text]
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "neutral"
    if 200 <= code < 300:
        return "ok"
    if 400 <= code < 500:
        return "warn"
    return "fail"


@register.filter
def ago(value) -> str:
    """Coarse age of a timestamp: "just now", "4m ago", "3h ago", "2d ago"."""
    if not value:
        return ""
    from django.utils import timezone

    try:
        seconds = (timezone.now() - value).total_seconds()
    except (TypeError, AttributeError):
        return ""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


@register.filter
def health_class(status) -> str:
    """Badge tone for the last health verdict of an account.

    ``misconfigured`` is amber, not red: upstream accepted the credential and only
    refused the model the probe asked for, so the operator has a setting to fix.
    """
    return {
        "healthy": "ok",
        "limited": "warn",
        "misconfigured": "warn",
        "unhealthy": "fail",
    }.get(str(status), "neutral")


@register.filter
def window_tone(state) -> str:
    """Colour a quota meter by how close the account is to the wall."""
    usage = state.get("usage_pct") if isinstance(state, dict) else None
    if not isinstance(state, dict) or state.get("stale"):
        return "meter-muted"
    if usage is None:
        return "meter-muted"
    if usage >= 100:
        return "meter-fail"
    if usage >= 90:
        return "meter-warn"
    return "meter-ok"


@register.filter
def value_for_key(row, key: str) -> object:
    """Read one key out of a chart row dict for the disclosure table."""
    if isinstance(row, dict):
        value = row.get(key, "")
        return "-" if value is None else value
    return ""


@register.simple_tag
def short_iso(value) -> str:
    if not value:
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S")


@register.simple_tag
def json_script_id(value: str) -> str:
    return mark_safe(f'id="{value}"')