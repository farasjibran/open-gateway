"""Operator console views. Server-rendered; HTMX only where it removes a full reload."""

from __future__ import annotations

import asyncio
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from apps.gateway import accounts as accounts_service
from apps.gateway import analysis, cooldown, health, probe, routing, snapshots
from apps.gateway.models import (
    AuthType,
    GatewayApiKey,
    HealthStatus,
    KeyPurpose,
    Provider,
    ProxyCall,
    RoutingStrategy,
    UpstreamAccount,
)
from apps.gateway.pool import get_account

from . import charts
from .forms import AccountEditForm, AccountForm, ClientKeyForm, RoutingForm

logger = logging.getLogger(__name__)


NEW_KEY_COOKIE = "gw_new_key"
NEW_KEY_SALT = "gateway.console.new-client-key"
NEW_KEY_MAX_AGE = 300
#: The purpose travels beside the raw value so the page knows which install panel to show.
NEW_KEY_PURPOSE_COOKIE = "gw_new_key_purpose"


def _flash_new_key(request: HttpRequest) -> str | None:
    """Read the one-time raw key left by ``client_keys``. Never raises."""
    raw = request.COOKIES.get(NEW_KEY_COOKIE)
    if not raw:
        return None
    try:
        return signing.loads(raw, salt=NEW_KEY_SALT, max_age=NEW_KEY_MAX_AGE)
    except signing.BadSignature:
        return None


def _is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def _filter_context(request: HttpRequest) -> dict:
    return {
        "filters": analysis.filters_from_params(request.GET),
        "model_options": analysis.available_models(),
        "token_options": analysis.available_tokens(),
        "effort_options": ["low", "medium", "high", "xhigh", "max"],
        "period_options": analysis.PERIOD_CHOICES,
        "provider_choices": Provider.choices,
        "period": analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end")),
    }


@login_required
def overview(request: HttpRequest) -> HttpResponse:
    period = analysis.resolve_period(1)
    qs = analysis.call_queryset(period)
    rows = analysis.account_rows(period)
    return render(
        request,
        "dashboard/overview.html",
        {
            "section": "overview",
            "period": period,
            "totals": analysis.totals(qs),
            "account_rows": rows,
            "recent_calls": list(qs.order_by("-created_at")[:10]),
            "strategy": routing.active_strategy(),
            "strategy_label": RoutingStrategy(routing.active_strategy()).label,
            "pool": {
                provider: [row for row in rows if row["provider"] == provider]
                for provider in Provider.values
            },
            "accounts_total": UpstreamAccount.objects.filter(is_active=True).count(),
            "keys_active": GatewayApiKey.objects.filter(is_active=True).count(),
        },
    )


# --- accounts -------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def account_list(request: HttpRequest) -> HttpResponse:
    provider = request.GET.get("provider") or request.POST.get("provider") or Provider.ANTHROPIC
    if provider not in Provider.values:
        provider = Provider.ANTHROPIC

    if request.method == "POST":
        form = AccountForm(request.POST, provider=provider)
        if form.is_valid():
            data = form.cleaned_data
            login = data.get("_chatgpt_login")
            try:
                accounts_service.create_account(
                    name=data["name"],
                    raw_token=data["raw_token"],
                    provider=form.provider,
                    auth_type=data.get("auth_type") or None,
                    priority=data.get("priority"),
                    weight=data.get("weight") or 1,
                    is_active=data.get("is_active", False),
                    notes=data.get("notes", ""),
                    base_url=data.get("base_url", ""),
                    refresh_token=login.refresh_token if login else "",
                )
            except accounts_service.AccountError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"Akun {data['name']} ditambahkan ke pool.")
                return HttpResponseRedirect(
                    f"{reverse('console-accounts')}?provider={form.provider}"
                )
    else:
        form = AccountForm(provider=provider)

    period = analysis.resolve_period(30)
    rows = analysis.account_rows(period, provider=provider)
    return render(
        request,
        "dashboard/accounts.html",
        {
            "section": "accounts",
            "provider": provider,
            "provider_label": Provider(provider).label,
            "account_rows": rows,
            "form": form,
            "provider_choices": Provider.choices,
            "auth_choices": UpstreamAccount._meta.get_field("auth_type").choices,
            "health_counts": {
                status: sum(1 for row in rows if row["health_status"] == status)
                for status in HealthStatus.values
            },
            "inactive_accounts": UpstreamAccount.objects.filter(
                provider=provider, is_active=False
            ),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def account_detail(request: HttpRequest, account_id: str) -> HttpResponse:
    account = get_object_or_404(UpstreamAccount, pk=account_id)

    if request.method == "POST":
        form = AccountEditForm(request.POST, provider=account.provider)
        if form.is_valid():
            data = form.cleaned_data
            try:
                accounts_service.update_account(
                    account,
                    name=data["name"],
                    priority=data["priority"],
                    weight=data["weight"],
                    is_active=data.get("is_active", False),
                    notes=data.get("notes", ""),
                    base_url=data.get("base_url", ""),
                    raw_token=data.get("raw_token", ""),
                    refresh_token=data.get("refresh_token", ""),
                )
            except accounts_service.AccountError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, "Perubahan akun disimpan.")
                return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))
    else:
        form = AccountEditForm(
            provider=account.provider,
            initial={
                "name": account.name,
                "priority": account.priority,
                "weight": account.weight,
                "is_active": account.is_active,
                "notes": account.notes,
                "base_url": account.base_url,
            },
        )

    period = analysis.resolve_period(30)
    rows = {
        row["id"]: row for row in analysis.account_rows(period, provider=account.provider)
    }
    return render(
        request,
        "dashboard/account_detail.html",
        {
            "section": "accounts",
            "account": account,
            "row": rows.get(str(account.id)),
            "form": form,
        },
    )


@login_required
@require_POST
def account_delete(request: HttpRequest, account_id: str) -> HttpResponse:
    account = get_object_or_404(UpstreamAccount, pk=account_id)
    provider = account.provider
    name = account.name
    accounts_service.delete_account(account)
    messages.success(request, f"Akun {name} dihapus dari pool.")
    return HttpResponseRedirect(f"{reverse('console-accounts')}?provider={provider}")


@login_required
@require_POST
def account_probe(request: HttpRequest, account_id: str) -> HttpResponse:
    account = get_object_or_404(UpstreamAccount, pk=account_id)
    pool_account = get_account(str(account.id), force=True)
    if pool_account is None:
        text = (
            "Akun tidak aktif atau tokennya tidak bisa didekripsi dengan "
            "GATEWAY_ENCRYPTION_KEY."
        )
        if _is_htmx(request):
            return render(
                request,
                "dashboard/partials/account_status.html",
                {"row": _row_for(account), "notice": {"tone": "fail", "text": text}},
            )
        messages.error(request, text)
        return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))

    result = probe.probe_single(pool_account)
    account.refresh_from_db()
    row = _row_for(account)

    if not result.ok:
        tone, text = "fail", f"Probe gagal: HTTP {result.status_code} {result.detail}"
    elif result.snapshot is None:
        tone = "info"
        text = (
            "Probe ok. Upstream tidak mengirim header limit, jadi akun ini kemungkinan "
            "API key biasa."
        )
    else:
        tone, text = "ok", "Probe ok, snapshot limit diperbarui."

    if _is_htmx(request):
        # The fragment carries its own feedback: a queued Django message would only
        # appear on the next full page load, which reads as "nothing happened".
        return render(
            request,
            "dashboard/partials/account_status.html",
            {"row": row, "notice": {"tone": tone, "text": text}},
        )

    {"ok": messages.success, "info": messages.info, "fail": messages.error}[tone](request, text)
    return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))


@login_required
@require_POST
def account_clear_cooldown(request: HttpRequest, account_id: str) -> HttpResponse:
    account = get_object_or_404(UpstreamAccount, pk=account_id)
    was_cooling = cooldown.is_cooling(account.token_fingerprint)
    accounts_service.clear_account_cooldown(account)
    account.refresh_from_db()
    if was_cooling:
        tone, text = "ok", f"Cooldown {account.name} direset."
    else:
        tone, text = "info", f"{account.name} tidak sedang cooldown."
    if _is_htmx(request):
        return render(
            request,
            "dashboard/partials/account_status.html",
            {"row": _row_for(account), "notice": {"tone": tone, "text": text}},
        )
    {"ok": messages.success, "info": messages.info}[tone](request, text)
    return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))

@login_required
@require_POST
def account_health_check(request: HttpRequest, account_id: str) -> HttpResponse:
    """One real request to this account's upstream, then report the verdict."""
    account = get_object_or_404(UpstreamAccount, pk=account_id)
    pool_account = get_account(str(account.id), force=True)
    if pool_account is None:
        text = (
            "Akun tidak aktif atau tokennya tidak bisa didekripsi dengan "
            "GATEWAY_ENCRYPTION_KEY."
        )
        if _is_htmx(request):
            return render(
                request,
                "dashboard/partials/account_status.html",
                {"row": _row_for(account), "notice": {"tone": "fail", "text": text}},
            )
        messages.error(request, text)
        return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))

    result = health.check_single(pool_account)
    account.refresh_from_db()
    detail = result.detail[:120]
    code = result.status_code or "-"
    if result.status == HealthStatus.HEALTHY:
        tone = "ok"
        text = f"Sehat. Upstream menjawab {code} dalam {result.latency_ms} ms."
    elif result.status == HealthStatus.LIMITED:
        tone = "info"
        text = f"Kuota terbatas (HTTP {code}, {result.latency_ms} ms): {detail}"
    elif result.status == HealthStatus.MISCONFIGURED:
        tone = "warn"
        text = (
            f"Kredensial diterima, tapi upstream menolak model probe (HTTP {code}, "
            f"{result.latency_ms} ms): {detail}. Set GATEWAY_PROBE_MODEL_* atau biarkan "
            f"akun ini mengirim traffic dulu supaya gateway tahu model yang berlaku."
        )
    else:
        tone = "fail"
        text = f"Tidak sehat (HTTP {code}, {result.latency_ms} ms): {detail}"

    if _is_htmx(request):
        return render(
            request,
            "dashboard/partials/account_status.html",
            {"row": _row_for(account), "notice": {"tone": tone, "text": text}},
        )
    {"ok": messages.success, "info": messages.info, "fail": messages.error}[tone](request, text)
    return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))


@login_required
@require_POST
def account_refresh_token(request: HttpRequest, account_id: str) -> HttpResponse:
    """Renew one ChatGPT account's access token from its refresh token."""
    account = get_object_or_404(UpstreamAccount, pk=account_id)
    if account.provider != Provider.OPENAI or account.auth_type != AuthType.CHATGPT_OAUTH:
        text = "Hanya akun ChatGPT yang punya refresh token."
    elif not account.encrypted_refresh_token:
        text = (
            "Akun ini belum punya refresh token. Tempel auth.json dari Codex untuk menambahkannya."
        )
    else:
        try:
            asyncio.run(accounts_service.refresh_account_token(account))
        except accounts_service.AccountError as exc:
            text = f"Refresh gagal: {exc}"
        else:
            account.refresh_from_db()
            text = f"Access token {account.name} diperpanjang."
    tone = "ok" if text.startswith("Access token") else "fail"
    if _is_htmx(request):
        return render(
            request,
            "dashboard/partials/account_status.html",
            {"row": _row_for(account), "notice": {"tone": tone, "text": text}},
        )
    {"ok": messages.success, "fail": messages.error}[tone](request, text)
    return HttpResponseRedirect(reverse("console-account-detail", args=[account.id]))


@login_required
@require_POST
def accounts_health_check(request: HttpRequest) -> HttpResponse:
    """Check every active account of a pool, then come back to the same tab."""
    provider = request.POST.get("provider") or ""
    if provider not in Provider.values:
        provider = ""
    summary = health.check_pool(provider or None, stale_only=False)
    if summary.get("disabled"):
        messages.info(request, "Health check dimatikan lewat GATEWAY_HEALTH_ENABLED.")
    else:
        messages.success(
            request,
            f"Health check: {summary['healthy']} sehat, {summary['limited']} terbatas, "
            f"{summary['unhealthy']} gagal, {summary['misconfigured']} model probe ditolak, "
            f"dari {summary['checked']} akun diperiksa.",
        )
    target = reverse("console-accounts")
    return HttpResponseRedirect(f"{target}?provider={provider}" if provider else target)


def _row_for(account: UpstreamAccount) -> dict | None:
    period = analysis.resolve_period(30)
    for row in analysis.account_rows(period, provider=account.provider):
        if row["id"] == str(account.id):
            return row
    return None


# --- client keys ----------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def client_keys(request: HttpRequest) -> HttpResponse:
    """Client keys, with the raw value handed over exactly once.

    Success redirects (post/redirect/get): rendering the page straight from the POST left
    the browser re-submitting on refresh, which quietly minted a second key with the same
    name. The value travels in a short lived signed cookie instead, so it survives the
    redirect without a secret landing in the URL, the page HTML or the session table.
    """
    if request.method == "POST":
        form = ClientKeyForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                key, raw_key = accounts_service.create_client_key(
                    name=data["name"],
                    owner_email=data.get("owner_email", ""),
                    expires_at=data.get("expires_at"),
                    purpose=data.get("purpose") or KeyPurpose.BOTH,
                )
            except accounts_service.AccountError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(
                    request,
                    f"Key {key.name} dibuat. Salin sekarang, tidak ditampilkan lagi.",
                )
                response = HttpResponseRedirect(reverse("console-client-keys"))
                response.set_cookie(
                    NEW_KEY_COOKIE,
                    signing.dumps(raw_key, salt=NEW_KEY_SALT),
                    max_age=NEW_KEY_MAX_AGE,
                    httponly=True,
                    samesite="Lax",
                    secure=request.is_secure(),
                )
                response.set_cookie(
                    NEW_KEY_PURPOSE_COOKIE,
                    key.purpose,
                    max_age=NEW_KEY_MAX_AGE,
                    httponly=True,
                    samesite="Lax",
                    secure=request.is_secure(),
                )
                return response
    else:
        form = ClientKeyForm()

    new_key = _flash_new_key(request)
    # Default is "all": the list is called issued keys, and a revoked key is still one the
    # operator issued. The tabs are there to narrow it, not to hide half of it.
    key_status = (request.GET.get("status") or "all").strip().lower()
    if key_status not in {"active", "revoked", "all"}:
        key_status = "all"
    key_page = accounts_service.paginate_keys(
        accounts_service.filter_keys(GatewayApiKey.objects.all(), key_status),
        request.GET.get("page"),
    )
    deletable = {
        str(key.id): True
        for key in key_page["rows"]
        if accounts_service.can_delete(key)
    }
    response = render(
        request,
        "dashboard/client_keys.html",
        {
            "section": "keys",
            "keys": key_page["rows"],
            "key_page": key_page,
            "key_status": key_status,
            "deletable_keys": deletable,
            "form": form,
            "new_key": new_key,
            "new_key_purpose": request.COOKIES.get(NEW_KEY_PURPOSE_COOKIE, ""),
        },
    )
    if new_key:
        # Shown once: a refresh must not repeat it.
        response.delete_cookie(NEW_KEY_COOKIE)
        response.delete_cookie(NEW_KEY_PURPOSE_COOKIE)
    return response


@login_required
@require_POST
def client_key_revoke(request: HttpRequest, key_id: str) -> HttpResponse:
    key = get_object_or_404(GatewayApiKey, pk=key_id)
    accounts_service.revoke_client_key(key)
    messages.success(request, f"Key {key.name} dicabut.")
    return HttpResponseRedirect(reverse("console-client-keys"))


@login_required
@require_POST
def client_key_delete(request: HttpRequest, key_id: str) -> HttpResponse:
    """Erase a revoked key once it is old enough.

    The row is the only trace that the credential existed, so the wait is deliberate: a
    key revoked days ago can go, one revoked an hour ago cannot.
    """
    key = get_object_or_404(GatewayApiKey, pk=key_id)
    if key.is_active:
        messages.error(request, "Key yang masih aktif dicabut dulu sebelum dihapus.")
        return HttpResponseRedirect(reverse("console-client-keys"))
    if not accounts_service.can_delete(key):
        moment = accounts_service.deletable_since(key)
        wait = f" ({moment:%d %b %Y})" if moment else ""
        messages.error(request, f"Key ini baru bisa dihapus{wait}.")
        return HttpResponseRedirect(reverse("console-client-keys"))
    name = key.name
    accounts_service.delete_client_key(key)
    messages.success(request, f"Key {name} dihapus.")
    return HttpResponseRedirect(reverse("console-client-keys"))


# --- routing --------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def routing_config(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        form = RoutingForm(request.POST)
        if form.is_valid():
            routing.set_strategy(form.cleaned_data["strategy"])
            messages.success(request, "Strategi routing diperbarui untuk semua worker.")
            return HttpResponseRedirect(reverse("console-routing"))
    else:
        form = RoutingForm(initial={"strategy": routing.active_strategy()})

    provider = request.GET.get("provider") or Provider.ANTHROPIC
    if provider not in Provider.values:
        provider = Provider.ANTHROPIC
    return render(
        request,
        "dashboard/routing.html",
        {
            "section": "routing",
            "form": form,
            "provider": provider,
            "provider_choices": Provider.choices,
            "strategy": routing.active_strategy(),
            "strategy_label": RoutingStrategy(routing.active_strategy()).label,
            "sticky_ttl_s": settings.GATEWAY_STICKY_TTL_SECONDS,
            "order": routing.describe(routing.select_candidates(provider)),
        },
    )


# --- call history ---------------------------------------------------------


@login_required
def call_history(request: HttpRequest) -> HttpResponse:
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    filters = analysis.filters_from_params(request.GET)
    qs = analysis.call_queryset(period, **filters)
    page = analysis.paginate(qs, request.GET.get("page"))
    context = {
        "section": "calls",
        **_filter_context(request),
        "page": page,
        "retention_note": "Audit rows are kept indefinitely; only quota snapshots expire.",
    }
    template = (
        "dashboard/partials/calls_table.html" if _is_htmx(request) else "dashboard/calls.html"
    )
    return render(request, template, context)


@login_required
def call_detail(request: HttpRequest, call_id: str) -> HttpResponse:
    call = get_object_or_404(ProxyCall, pk=call_id)
    template = "dashboard/partials/call_detail.html" if _is_htmx(request) else "dashboard/call_detail.html"
    return render(request, template, {"section": "calls", "call": call})


# --- analysis -------------------------------------------------------------


def _trend_section(section: str, points, x_key: str, title: str, notice: str = "") -> dict:
    """Two single-metric panels instead of one shared axis.

    Calls are counted in tens and output tokens in hundred-thousands; on a shared axis
    the token line flattens the call line into the baseline, so each metric gets its own
    scale and the shared bucket labels stay in the table below both panels.
    """
    return {
        "section_key": section,
        "title": title,
        "notice": notice,
        "charts": [
            {
                "key": "calls",
                "label": "Calls",
                "chart": charts.line_chart(
                    points,
                    x_key=x_key,
                    series=[{"key": "calls", "label": "Calls", "color": "accent"}],
                    title=f"{title} (calls)",
                ),
            },
            {
                "key": "output_tokens",
                "label": "Output tokens",
                "chart": charts.line_chart(
                    points,
                    x_key=x_key,
                    series=[{"key": "output_tokens", "label": "Output tokens", "color": "ink"}],
                    title=f"{title} (output tokens)",
                ),
            },
        ],
        "table_columns": [(x_key, "Bucket"), ("calls", "Calls"), ("output_tokens", "Output tokens")],
        "table_rows": list(points),
    }


def _analysis_section(request: HttpRequest, section: str) -> dict:
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    filters = analysis.filters_from_params(request.GET)
    qs = analysis.call_queryset(period, **filters)

    if section == "trend_daily":
        return _trend_section(
            "trend_daily",
            analysis.trend_daily(qs),
            "date",
            "Calls and output tokens per day",
        )

    if section == "trend_hourly":
        data = analysis.trend_hourly(period, **filters)
        return _trend_section(
            "trend_hourly",
            data["points"],
            "hour",
            "Calls and output tokens per hour",
            notice=data["message"],
        )

    if section == "token_timeline":
        data = analysis.token_timeline(qs)
        lanes = [
            {
                "fingerprint": lane["fingerprint"],
                "label": lane["label"],
                "hue": lane["hue"],
                "index": index,
            }
            for index, lane in enumerate(data["lanes"])
        ]
        chart = charts.lane_chart(lanes, data["points"], title="Account lanes over time")
        return {
            "section_key": "token_timeline",
            "title": "Which account served each call",
            "charts": [{"key": "lanes", "label": "Account lanes", "chart": chart}],
            "table_columns": chart.columns,
            "table_rows": chart.rows,
            "lanes": lanes,
            "capped": data["capped"],
        }

    if section == "limit_trend":
        data = analysis.limit_trend(period, provider=filters["provider"])
        chart = charts.stacked_series_chart(
            data["series"], title="Peak quota utilization per account", value_key="peak_5h"
        )
        return {
            "section_key": "limit_trend",
            "title": "Quota utilization trend",
            "charts": [{"key": "peak_5h", "label": "Peak quota window", "chart": chart}],
            "table_columns": chart.columns,
            "table_rows": chart.rows,
            "bucketed": data["bucketed"],
            "series": data["series"],
        }

    return {"section_key": section, "title": "Unknown section", "missing": True}


@login_required
def analysis_dashboard(request: HttpRequest) -> HttpResponse:
    period = analysis.resolve_period(request.GET.get("days"), request.GET.get("date_end"))
    filters = analysis.filters_from_params(request.GET)

    section = request.GET.get("section")
    if section:
        context = {**_filter_context(request), **_analysis_section(request, section)}
        template = (
            "dashboard/partials/analysis_section.html"
            if _is_htmx(request)
            else "dashboard/analysis.html"
        )
        if not _is_htmx(request):
            context.update(_analysis_body(request, period, filters))
        return render(request, template, context)

    context = {
        "section": "analysis",
        **_filter_context(request),
        **_analysis_body(request, period, filters),
    }
    return render(request, "dashboard/analysis.html", context)


def _analysis_body(request: HttpRequest, period, filters) -> dict:
    data = analysis.dashboard(period, **filters)
    return {
        "period": period,
        "totals": data["totals"],
        "accounts_active": data["accounts_active"],
        "account_rows": data["accounts"],
        "model_rows": data["models"],
        "effort_rows": data["efforts"],
        "client_rows": data["clients"],
        "chart_sections": [
            ("trend_daily", "Calls per day"),
            ("trend_hourly", "Calls per hour"),
            ("token_timeline", "Account lanes"),
            ("limit_trend", "Quota trend"),
        ],
    }


@login_required
@require_POST
def analysis_probe_limits(request: HttpRequest) -> HttpResponse:
    summary = probe.probe_pool(only_missing=False)
    created = snapshots.take_snapshot()
    if summary["failed"]:
        messages.warning(
            request,
            f"Probe selesai: {summary['ok']} ok, {summary['failed']} gagal, {created} snapshot ditulis.",
        )
    else:
        messages.success(
            request, f"Probe selesai: {summary['ok']} akun ok, {created} snapshot ditulis."
        )
    return HttpResponseRedirect(reverse("console-analysis"))