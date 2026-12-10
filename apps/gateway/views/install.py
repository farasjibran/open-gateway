"""The one line installer for client machines.

A user who wants Claude Code through this gateway should not have to learn what an
environment variable is, or which base URL form the CLI appends to. This serves a shell
script (plus a PowerShell twin) that verifies the client key against this gateway, installs
Claude Code when it is missing, and leaves both a ``claude-gw`` wrapper and the ``env``
block in ``~/.claude/settings.json``, so plain ``claude`` already talks to the pool.

The gateway URL is baked in at serve time (``GATEWAY_PUBLIC_URL``, else the request host),
which is the whole reason these are templates rather than static files.
"""

from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET

SHELL_TYPE = "text/x-shellscript; charset=utf-8"
POWERSHELL_TYPE = "text/plain; charset=utf-8"


def base_url(request: HttpRequest) -> str:
    """The URL a client machine can reach: the setting when configured, else this request."""
    configured = settings.GATEWAY_PUBLIC_URL
    if configured:
        return configured
    return request.build_absolute_uri("/").rstrip("/")


def _render(request: HttpRequest, template: str, content_type: str, filename: str) -> HttpResponse:
    body = render_to_string(
        template, {"base_url": base_url(request), "version": settings.GATEWAY_VERSION}
    )
    response = HttpResponse(body, content_type=content_type)
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    # A cached installer would keep handing out a script that points at an old URL.
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def script(request: HttpRequest) -> HttpResponse:
    """``GET /install.sh``: ``curl -fsSL <gateway>/install.sh | bash -s -- --token gw_...``"""
    return _render(request, "gateway/install.sh", SHELL_TYPE, "install.sh")


@require_GET
def powershell(request: HttpRequest) -> HttpResponse:
    """``GET /install.ps1``: ``irm <gateway>/install.ps1 | iex``."""
    return _render(request, "gateway/install.ps1", POWERSHELL_TYPE, "install.ps1")
