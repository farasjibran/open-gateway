"""The one-off ENV import command for a pre-existing Claude pool."""

from __future__ import annotations

import pytest

from apps.gateway import accounts
from apps.gateway.models import UpstreamAccount

pytestmark = pytest.mark.django_db


def test_seed_imports_deduplicated_accounts(monkeypatch):
    monkeypatch.setenv(
        "LLM_PROXY_ANTHROPIC_KEYS",
        "sk-ant-oat01-token-a, sk-ant-oat01-token-b\nsk-ant-oat01-token-a",
    )
    monkeypatch.setenv(
        "LLM_PROXY_ANTHROPIC_KEY_EMAILS", "pro-1@example.test, pro-2@example.test"
    )

    created = accounts.seed_from_environment()

    assert created == 2
    assert list(UpstreamAccount.objects.order_by("priority").values_list("name", flat=True)) == [
        "pro-1@example.test",
        "pro-2@example.test",
    ]


def test_seed_falls_back_to_generated_names(monkeypatch):
    monkeypatch.setenv("LLM_PROXY_ANTHROPIC_KEYS", "sk-ant-oat01-token-a")
    monkeypatch.delenv("LLM_PROXY_ANTHROPIC_KEY_EMAILS", raising=False)

    accounts.seed_from_environment()

    assert UpstreamAccount.objects.get().name == "claude-1"


def test_seed_skips_tokens_that_already_exist(monkeypatch):
    monkeypatch.setenv("LLM_PROXY_ANTHROPIC_KEYS", "sk-ant-oat01-token-a")

    assert accounts.seed_from_environment() == 1
    assert accounts.seed_from_environment() == 0
    assert UpstreamAccount.objects.count() == 1


def test_seed_without_environment_variables_does_nothing(monkeypatch):
    monkeypatch.delenv("LLM_PROXY_ANTHROPIC_KEYS", raising=False)
    assert accounts.seed_from_environment() == 0
    assert UpstreamAccount.objects.count() == 0


def test_seed_command_reports_the_import(monkeypatch, capsys):
    from django.core.management import call_command

    monkeypatch.setenv("LLM_PROXY_ANTHROPIC_KEYS", "sk-ant-oat01-token-a")
    call_command("seed_accounts", verbosity=0)
    assert "accounts imported: 1" in capsys.readouterr().out