"""Console forms. Field help text carries the operator-facing explanation."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta

from django import forms
from django.utils import timezone

from apps.gateway import chatgpt
from apps.gateway.models import AuthType, KeyPurpose, Provider, RoutingStrategy

#: Credential kinds offered per pool. A ChatGPT subscription token in the Claude pool is
#: not a preference, it is a mistake, so the choice list is scoped by the active tab.
AUTH_TYPE_CHOICES: dict[str, list[tuple[str, str]]] = {
    Provider.ANTHROPIC: [
        ("", "Detect from token"),
        (AuthType.OAUTH, "Claude subscription token (claude setup-token)"),
        (AuthType.API_KEY, "Anthropic API key"),
    ],
    Provider.OPENAI: [
        ("", "Detect from token"),
        (AuthType.CHATGPT_OAUTH, "ChatGPT subscription token (Codex)"),
        (AuthType.API_KEY, "OpenAI API key"),
    ],
}


def auth_type_choices(provider: str) -> list[tuple[str, str]]:
    return AUTH_TYPE_CHOICES.get(provider, AUTH_TYPE_CHOICES[Provider.ANTHROPIC])


class StyledForm(forms.Form):
    """Applies the console input classes once, so templates just render ``{{ field }}``."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "checkbox")
            else:
                field.widget.attrs.setdefault("class", "field-input")


class AccountForm(StyledForm):
    """Add an account to the pool of the active tab.

    The provider is not a field: the console already knows it from the tab the operator
    is standing on, and a second control that can disagree with the first is a bug
    waiting to happen. The view passes it in.
    """

    def __init__(self, *args, provider: str = Provider.ANTHROPIC, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.provider = provider if provider in Provider.values else Provider.ANTHROPIC
        self.fields["auth_type"].choices = auth_type_choices(self.provider)
        if self.provider != Provider.OPENAI:
            # A Codex login is a ChatGPT thing. Offering the field in the Claude pool would
            # invite a paste that cannot work there.
            self.fields.pop("codex_auth_json", None)

    def clean_auth_type(self) -> str:
        """Reject a credential type that does not exist in the active pool (forged POST)."""
        auth_type = self.cleaned_data.get("auth_type") or ""
        allowed = {value for value, _ in auth_type_choices(self.provider)}
        if auth_type and auth_type not in allowed:
            raise forms.ValidationError("Jenis kredensial ini tidak berlaku untuk pool yang dipilih.")
        return auth_type

    def clean(self) -> dict:
        """A pasted Codex login replaces the token field.

        The login file carries the access token, the refresh token and the workspace id, so
        asking for both would mean asking the operator for the same secret twice.
        """
        cleaned = super().clean()
        document = (cleaned.get("codex_auth_json") or "").strip()
        if not document:
            if not (cleaned.get("raw_token") or "").strip():
                self.add_error("raw_token", "Token akun wajib diisi.")
            return cleaned
        try:
            login = chatgpt.parse_codex_auth(json.loads(document))
        except (ValueError, TypeError) as exc:
            self.add_error("codex_auth_json", f"File auth.json tidak bisa dibaca: {exc}")
            return cleaned
        cleaned["raw_token"] = login.access_token
        cleaned["_chatgpt_login"] = login
        return cleaned

    name = forms.CharField(
        max_length=150,
        label="Account name",
        help_text="Human label, usually the subscription email.",
    )
    auth_type = forms.ChoiceField(
        choices=[],
        required=False,
        label="Credential type",
        help_text="Leave on detect unless the token is ambiguous.",
    )
    raw_token = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        label="Token",
        help_text="Paste the whole value, including the sk- prefix.",
    )
    codex_auth_json = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 4, "spellcheck": "false"}),
        label="Codex auth.json",
        help_text=(
            "For a ChatGPT subscription: paste the whole ~/.codex/auth.json file instead of "
            "the token. It carries the refresh token, so the account keeps working after the "
            "access token expires."
        ),
    )
    priority = forms.IntegerField(
        required=False,
        min_value=0,
        label="Priority",
        help_text="Lower runs first under the priority failover strategy.",
    )
    weight = forms.IntegerField(
        min_value=1, max_value=20, initial=1, label="Weight", help_text="Share under weighted round robin."
    )
    is_active = forms.BooleanField(required=False, initial=True, label="Active")
    base_url = forms.CharField(
        required=False,
        max_length=255,
        label="Upstream base URL",
        help_text="Leave empty to use the configured default for this provider.",
    )
    notes = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Notes"
    )


class AccountEditForm(StyledForm):
    """Edit without touching the credential; rotation is a separate opt-in."""

    def __init__(self, *args, provider: str = Provider.ANTHROPIC, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if provider != Provider.OPENAI:
            # Only a ChatGPT subscription has a refresh token. Offering the field in the
            # Claude pool would invite a paste that cannot work there.
            self.fields.pop("refresh_token", None)

    name = forms.CharField(max_length=150, label="Account name")
    priority = forms.IntegerField(min_value=0, label="Priority")
    weight = forms.IntegerField(min_value=1, max_value=20, label="Weight")
    is_active = forms.BooleanField(required=False, label="Active")
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Notes")
    base_url = forms.CharField(required=False, max_length=255, label="Upstream base URL")
    raw_token = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        label="Rotate token",
        help_text="Only fill this in to replace the stored credential.",
    )
    refresh_token = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        label="Refresh token",
        help_text=(
            "Only for a ChatGPT subscription: the token that mints a new access token when the "
            "current one expires. It is stored encrypted."
        ),
    )


class ClientKeyForm(StyledForm):
    name = forms.CharField(
        max_length=120, label="Key name", help_text="Where this key will be installed."
    )
    owner_email = forms.EmailField(
        required=False, label="Owner email", help_text="Shown in the audit trail."
    )
    purpose = forms.ChoiceField(
        choices=KeyPurpose.choices,
        required=False,
        initial=KeyPurpose.CLAUDE_CODE,
        label="Used by",
        help_text=(
            "Claude Code needs the installer; an OpenAI compatible agent only needs the "
            "environment variables."
        ),
    )
    expires_at = forms.DateField(
        required=False,
        label="Expires at",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text="Leave empty for no expiry.",
    )

    def clean_purpose(self) -> str:
        """An empty choice means the operator did not pick one: assume Claude Code.

        The installer is the more demanding path, so it is the safer default: the page then
        shows the installer rather than a bare env block that silently does nothing for a CLI
        whose settings file wins over the environment.
        """
        value = self.cleaned_data.get("purpose") or ""
        return value if value in KeyPurpose.values else KeyPurpose.CLAUDE_CODE

    def clean_expires_at(self):
        """A date means "until the end of that day" so the key survives its own last day."""
        value = self.cleaned_data.get("expires_at")
        if value is None:
            return None
        end_of_day = datetime.combine(value + timedelta(days=1), time.min, tzinfo=UTC) - timedelta(
            seconds=1
        )
        if end_of_day <= timezone.now():
            raise forms.ValidationError("Tanggal kedaluwarsa sudah lewat.")
        return end_of_day


class RoutingForm(StyledForm):
    strategy = forms.ChoiceField(
        choices=RoutingStrategy.choices,
        label="Quota strategy",
        help_text="Applies to both provider pools immediately, no restart needed.",
    )