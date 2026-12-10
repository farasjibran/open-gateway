"""One base URL for every client, whatever suffix the client appends.

Each SDK appends its own convention to the base it was configured with, and people paste
whatever an older README said:

* Anthropic SDK and Claude Code append ``/v1/messages``.
* The OpenAI SDK appends ``/chat/completions`` to a base that is expected to end in ``/v1``.
* A console page used to hand out ``.../api``, an OpenAI snippet ``.../api/v1``.

So a working base of ``http://host/api/v1`` plus Anthropic's own ``/v1/messages`` becomes
``/api/v1/v1/messages``, which used to be a 404 that looked like the gateway was broken.
Hermes even probes a base first and then appends the path for the compatibility mode it
detected, which is exactly that doubled case.

This middleware normalises the path before routing: any run of ``/v1`` segments, with or
without a leading ``/api``, collapses to ``/api/v1``, and the bare suffixes reach the same
place. Nothing is redirected, so a POST keeps its body and the client sees one round trip.
"""

from __future__ import annotations

import re
from typing import Callable

from django.http import HttpRequest, HttpResponse

#: Endpoints the relay serves, without any version prefix.
RELAY_SUFFIXES = ("messages", "count_tokens", "models", "responses", "chat/completions")

_SUFFIX = "|".join(re.escape(suffix) for suffix in RELAY_SUFFIXES)

#: ``/v1/x``, ``/api/v1/x``, ``/api/v1/v1/x`` and anything deeper, with an optional id.
VERSIONED_PATH = re.compile(
    rf"^/(?:api/)?(?:v1/)+(?P<rest>{_SUFFIX})(?:/(?P<model>[^/]+))?$"
)

#: ``/x``, for a client handed the bare host.
BARE_PATH = re.compile(rf"^/(?P<rest>{_SUFFIX})(?:/(?P<model>[^/]+))?$")

#: ``/api/x``, for a client handed ``.../api`` that appends its own suffix.
API_PATH = re.compile(rf"^/api/(?P<rest>{_SUFFIX})(?:/(?P<model>[^/]+))?$")

CANONICAL = "/api/v1/{rest}"


def canonical_path(path: str) -> str | None:
    """The path this request should be routed to, or ``None`` when it is already fine."""
    match = VERSIONED_PATH.match(path) or API_PATH.match(path) or BARE_PATH.match(path)
    if match is None:
        return None
    target = CANONICAL.format(rest=match.group("rest"))
    model = match.group("model")
    if model:
        target = f"{target}/{model}"
    return None if target == path else target


class RelayPathAliases:
    """Rewrite the request path in place, before URL resolution."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        target = canonical_path(request.path_info)
        if target is not None:
            # Both attributes are read downstream: the resolver uses path_info, the audit
            # row and logs use path.
            request.path_info = target
            request.path = target
        return self.get_response(request)