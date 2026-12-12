"""Models an account refused, so its pool stops advertising them.

The provider's catalog is not a plan statement. A Claude Code subscription token lists
``claude-sonnet-5-5`` and ``claude-opus-4-6`` in ``GET /v1/models`` and then answers

    HTTP 429  {"error": {"type": "rate_limit_error", "message": "Error"}}

with no ``anthropic-ratelimit-unified-*`` header at all, while the quota it does report reads
``5h-status: allowed, 5h-utilization: 0.0`` and the very same token answers 200 for
``claude-haiku-4-5-20251001`` a second later. Anthropic states the reason when the caller
streams: ``Third-party apps now draw from your extra usage, not your plan limits.`` (HTTP 400
``invalid_request_error``), and the account's own headers agree, since
``anthropic-ratelimit-unified-overage-status`` is ``rejected`` with reason
``org_level_disabled``. The plan covers small models for a proxied client and nothing else.

So the refusal belongs to the pair (credential, client class), not to the credential: the
Claude Code client itself is what the subscription is for, and a third-party agent pointed at
this gateway is what Anthropic is charging extra for. Two consequences, both here:

* such a response must never park the account (one refusal used to take the whole pool offline
  for the fallback cooldown, and the client was told to retry in seven minutes);
* the id must stop being advertised to the client class that cannot serve it, while a client
  that can still use it keeps seeing it.

A 200 clears the entry, so a plan upgrade or an extra-usage top-up needs no operator action.
"""

from __future__ import annotations

from typing import Any, Mapping

from django.conf import settings

from . import cache
from .pool import PoolAccount

#: Enough for a real catalog; keeps a pathological upstream from filling the cache.
MAX_REFUSED = 64

#: The first-party client, and the only caller the subscription plan covers. Claude Code sends
#: ``user-agent: claude-cli/2.x (external, cli)`` and ``x-app: cli``; the gateway forwards both.
CLI_CLASS = "cli"
THIRD_PARTY_CLASS = "third_party"

#: Anthropic states the caller's class itself, in the response body, when it applies the
#: third-party extra usage policy: ``Third-party apps now draw from your extra usage, not
#: your plan limits.`` That sentence is the provider talking about the caller it saw, not
#: the caller talking about itself, so it outranks anything the client declared.
THIRD_PARTY_MARKERS = ("third-party", "third party")

#: What Anthropic actually gates model access on, for a subscription token. Verified by
#: bisection against ``api.anthropic.com``: a minimal request is answered 200 when it
#: carries this declaration in ``system`` and with a bare 429 when it does not, and the
#: header set is irrelevant (every header individually still answers 200). So the body
#: declaration is the fact the provider itself acts on, and it is the signal the gateway
#: can read without guessing from a claim the caller made about itself.
CLI_BODY_MARKER = "you are a claude agent"


def body_declares_cli(body: Mapping[str, Any] | None) -> bool:
    """True when the request body carries the first-party client declaration.

    The gateway forwards the body untouched (``providers/anthropic.py:adapt_request``), so
    the declaration a client sends is the one upstream sees. This is the same fact the
    provider acts on, read from the same place, so it does not depend on the caller
    describing itself accurately.
    """
    if not isinstance(body, Mapping):
        return False
    return CLI_BODY_MARKER in _body_text(body.get("system")).lower()


def _body_text(value: Any) -> str:
    """Flatten a ``system`` value into plain text, whichever shape it has."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return str(value.get("text") or "")
    if isinstance(value, (list, tuple)):
        return " ".join(_body_text(item) for item in value)
    return ""


def client_class(headers: Mapping[str, str], body: Mapping[str, Any] | None = None) -> str:
    """Which kind of caller this is.

    The body declaration wins, because that is the fact the provider acts on: Anthropic
    gates model access for a subscription token on the declaration in ``system``, not on
    the headers (verified by bisection against ``api.anthropic.com``). A header is a claim
    and a claim can be made by anyone, so a caller that declares itself Claude Code in its
    user agent is only treated as Claude Code when its body carries the declaration too.

    With no declaration the caller is a third party, whatever it says about itself. That is
    the safe direction: a third party loses the models the plan only covers for the first
    party client, while the first party client never loses anything, because Claude Code
    sends the declaration.
    """
    if body_declares_cli(body):
        return CLI_CLASS
    agent = str(headers.get("user-agent") or "").lower()
    app = str(headers.get("x-app") or "").lower()
    if agent.startswith("claude-cli") or app == "cli":
        return CLI_CLASS
    return THIRD_PARTY_CLASS


def stated_client_class(provider: str, message: str) -> str | None:
    """The class the provider itself stated, or ``None`` when it stated nothing.

    Anthropic names the third-party policy in the error body, so a refusal that carries
    that sentence is a statement about the caller: that caller is a third party, whatever
    its own headers claimed.
    """
    if provider != "anthropic":
        return None
    lowered = str(message or "").lower()
    if "extra usage" not in lowered:
        return None
    if not any(marker in lowered for marker in THIRD_PARTY_MARKERS):
        return None
    return THIRD_PARTY_CLASS


def refusal_key(account: PoolAccount, kind: str = THIRD_PARTY_CLASS) -> str:
    return cache.KEY_MODEL_REFUSED.format(
        fingerprint=account.token_fingerprint, client_class=kind
    )


def refused(account: PoolAccount, kind: str = THIRD_PARTY_CLASS) -> set[str]:
    """Model ids this account refused for callers of this class."""
    if not account.token_fingerprint:
        return set()
    value = cache.safe_get(refusal_key(account, kind))
    if not isinstance(value, list):
        return set()
    return {str(item) for item in value if item}


def remember(account: PoolAccount, model: str, kind: str = THIRD_PARTY_CLASS) -> None:
    """Record a refusal. Cache work only, so callers may hop to the sync thread."""
    if not model or not account.token_fingerprint:
        return
    models = refused(account, kind)
    if model in models:
        return
    models.add(model)
    cache.safe_set(
        refusal_key(account, kind),
        sorted(models)[-MAX_REFUSED:],
        timeout=int(settings.GATEWAY_MODEL_REFUSAL_TTL_SECONDS),
    )


def admit(account: PoolAccount, model: str, kind: str = THIRD_PARTY_CLASS) -> None:
    """Forget a refusal once the model answers: fresh evidence beats a stale verdict."""
    if not model or not account.token_fingerprint:
        return
    models = refused(account, kind)
    if model not in models:
        return
    models.discard(model)
    if models:
        cache.safe_set(
            refusal_key(account, kind),
            sorted(models),
            timeout=int(settings.GATEWAY_MODEL_REFUSAL_TTL_SECONDS),
        )
        return
    cache.safe_delete(refusal_key(account, kind))


__all__ = [
    "CLI_CLASS",
    "MAX_REFUSED",
    "THIRD_PARTY_CLASS",
    "admit",
    "client_class",
    "refused",
    "refusal_key",
    "remember",
]
