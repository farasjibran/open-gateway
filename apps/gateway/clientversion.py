"""The version of each CLI, learned from traffic or looked up.

Two different facts live here, and they are kept apart on purpose.

The version a client's own user agent reports is evidence *about that client*, and it is
per account: relaying the real Codex CLI teaches the gateway which catalog generation to
ask for. The newest published release is a fact *about the world*, and it is global.

The Codex catalog is gated by that generation. Asked with a stale number, the answer is a
short list that hides the models the plan does include (``gpt-6-luna`` stayed hidden for
every version below 1.0.0), so the number asked with decides what the gateway can offer.
A hardcoded default therefore goes out of date silently: one morning the models are gone
and no operator ever learns why. So the fallback is looked up instead, and the configured
value is only the last resort for a gateway that cannot reach the registry.

The lookup is a network call, so it happens in the scheduled work
(``manage.py refresh_cli_versions``) and not in the relay path: the relay must never wait
on a second provider.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping

import httpx
from django.conf import settings

from . import cache

logger = logging.getLogger(__name__)

#: The npm packages the two CLIs ship as. The registry is the release feed for both.
CODEX_PACKAGE = "@openai/codex"
CLAUDE_CODE_PACKAGE = "@anthropic-ai/claude-code"

#: Where the newest published version of a package is stated.
NPM_LATEST_URL = "https://registry.npmjs.org/{package}/latest"

#: The Codex CLI names itself in its user agent, and that version is what gates the model
#: catalog: the same token asked with ``client_version=0.0.0`` hides ``gpt-6-luna`` and
#: with ``0.175.0`` lists it. So the version is learned from real traffic, not guessed.
CODEX_USER_AGENT = re.compile(r"codex_cli_rs/(\d+\.\d+\.\d+)")

#: Claude Code names itself the same way. Its version gates nothing upstream (the catalog
#: on the Anthropic side is not version gated), so it is recorded for the operator to see
#: which client generation is actually talking to the pool.
CLAUDE_CLI_USER_AGENT = re.compile(r"claude-cli/(\d+\.\d+\.\d+)")

#: A version is three numbers, nothing else. Anything else is not a version.
VERSION = re.compile(r"^\d+\.\d+\.\d+$")

#: How long the registry answer is trusted. A release per day is plenty, and a day keeps
#: the lookup off the hot path.
DEFAULT_LOOKUP_TTL = 6 * 60 * 60

#: How long the registry may take before the lookup is given up on.
DEFAULT_LOOKUP_TIMEOUT = 5.0


def _version_from(user_agent: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(user_agent or "")
    return match.group(1) if match else ""


def codex_version(user_agent: str) -> str:
    """``0.175.0`` out of ``codex_cli_rs/0.175.0 (...)``, or empty when it is not the CLI."""
    return _version_from(user_agent, CODEX_USER_AGENT)


def claude_cli_version(user_agent: str) -> str:
    """``2.1.311`` out of ``claude-cli/2.1.311 (external, cli)``, or empty."""
    return _version_from(user_agent, CLAUDE_CLI_USER_AGENT)


def is_version(value: str) -> bool:
    """True when the string is a plain ``x.y.z`` version."""
    return bool(value) and bool(VERSION.match(value.strip()))


def published_key(package: str) -> str:
    return cache.KEY_CLI_LATEST.format(package=package)


def published_version(package: str) -> str:
    """The newest published release of a package, as last looked up. ``""`` when unknown."""
    value = cache.safe_get(published_key(package))
    return str(value) if is_version(str(value or "")) else ""


def fetch_latest_release(package: str, timeout: float = DEFAULT_LOOKUP_TIMEOUT) -> str:
    """Ask the registry for the newest published version of a package.

    Returns ``""`` on any failure: a gateway that cannot reach the registry keeps serving
    the catalog with the version it already knows, which is better than refusing to serve.
    """
    url = NPM_LATEST_URL.format(package=package.replace("/", "%2F"))
    try:
        response = httpx.get(url, timeout=timeout, follow_redirects=False)
    except httpx.HTTPError as exc:
        logger.debug("cli release lookup failed for %s: %s", package, exc.__class__.__name__)
        return ""
    if response.status_code != 200:
        logger.debug("cli release lookup for %s answered HTTP %s", package, response.status_code)
        return ""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    version = str(payload.get("version") or "")
    return version if is_version(version) else ""


def refresh_published_versions(timeout: float = DEFAULT_LOOKUP_TIMEOUT) -> dict[str, str]:
    """Look up both packages and remember the answers.

    Called from the scheduled work, so the relay path never waits on the registry. The
    answer is cached for ``GATEWAY_CLI_VERSION_TTL_SECONDS``, so a command that runs every
    quarter of an hour costs two cache reads and no network at all.
    """
    found: dict[str, str] = {}
    for package in (CODEX_PACKAGE, CLAUDE_CODE_PACKAGE):
        version = fetch_latest_release(package, timeout)
        if not version:
            continue
        cache.safe_set(
            published_key(package),
            version,
            timeout=int(settings.GATEWAY_CLI_VERSION_TTL_SECONDS),
        )
        found[package] = version
    return found


def codex_catalog_version(learned: str = "") -> str:
    """The ``client_version`` to ask the Codex catalog with.

    What the account's own client reported wins, because that is the generation the
    account was actually asked about. Then the newest published release, so an account
    that has never relayed a CLI request is not stuck on a number that went stale. Then
    the configured default, which is the last resort for a gateway with no registry
    access.
    """
    if is_version(learned or ""):
        return learned.strip()
    published = published_version(CODEX_PACKAGE)
    if published:
        return published
    return str(settings.GATEWAY_CHATGPT_CLIENT_VERSION or "")


def claude_code_version(learned: str = "") -> str:
    """The Claude Code version in play: what the client reported, else the newest release."""
    if is_version(learned or ""):
        return learned.strip()
    return published_version(CLAUDE_CODE_PACKAGE)


def remember_version(fingerprint: str, provider: str, version: str) -> None:
    """Keep the version a client reported, for the next catalog call and the console."""
    if not fingerprint or not version or not is_version(version):
        return
    key = (
        cache.KEY_CLAUDE_VERSION.format(fingerprint=fingerprint)
        if provider == "anthropic"
        else cache.KEY_CHATGPT_VERSION.format(fingerprint=fingerprint)
    )
    if cache.safe_get(key) != version:
        cache.safe_set(key, version, timeout=int(settings.GATEWAY_CLI_VERSION_TTL_SECONDS))


def learned_version(fingerprint: str, provider: str) -> str:
    """The version this account's own client reported, or ``""``."""
    if not fingerprint:
        return ""
    key = (
        cache.KEY_CLAUDE_VERSION.format(fingerprint=fingerprint)
        if provider == "anthropic"
        else cache.KEY_CHATGPT_VERSION.format(fingerprint=fingerprint)
    )
    value = cache.safe_get(key)
    return str(value) if is_version(str(value or "")) else ""


def version_for(fingerprint: str, provider: str, auth_type: str = "") -> str:
    """The CLI version this account is being served by, for the console and the API.

    An OpenAI API key is not served by the Codex CLI, so it has no CLI version to show.
    """
    learned = learned_version(fingerprint, provider)
    if provider == "anthropic":
        return claude_code_version(learned)
    if auth_type == "chatgpt_oauth":
        return codex_catalog_version(learned)
    return ""


def version_from_headers(headers: Mapping[str, Any]) -> tuple[str, str]:
    """``(provider, version)`` a request's own headers report, or ``("", "")``."""
    agent = str(headers.get("user-agent") or "")
    codex = codex_version(agent)
    if codex:
        return "openai", codex
    claude = claude_cli_version(agent)
    if claude:
        return "anthropic", claude
    return "", ""


__all__ = [
    "CLAUDE_CODE_PACKAGE",
    "CODEX_PACKAGE",
    "claude_cli_version",
    "claude_code_version",
    "codex_catalog_version",
    "codex_version",
    "fetch_latest_release",
    "learned_version",
    "published_version",
    "refresh_published_versions",
    "remember_version",
    "version_for",
    "version_from_headers",
]
