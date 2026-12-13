# CLAUDE.md

Operator-facing notes for working in this repository. Read this before touching the
proxy or the console.

## What this is

A reverse proxy that pools upstream credentials for two providers (Anthropic `Claude`,
OpenAI `ChatGPT`) behind gateway-issued API keys, plus a server-rendered operator
console. Clients keep their real SDK; only the base URL and the key change.

Django 5.2 on ASGI (uvicorn). Tailwind v4 built by the standalone CLI. No Celery, no
broker: scheduled work is management commands driven by `docker/cron.sh`.

## Commands

```bash
uv sync                              # install (py3.13)
npm install && npm run build:css     # required after template/CSS changes
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run uvicorn config.asgi:application --reload --no-access-log   # dev server, ASGI only

uv run pytest                        # full suite, no network, no Redis
uv run pytest apps/gateway/tests/test_proxy_anthropic.py -q
uv run python manage.py check
uv run python manage.py check --deploy            # with DJANGO_DEBUG=0

# scheduled work
uv run python manage.py snapshot_tokens           # every 5 min
uv run python manage.py probe_tokens              # every 15 min, quota windows
uv run python manage.py check_health              # every 10 min, real health
uv run python manage.py refresh_cli_versions      # hourly, newest CLI releases
uv run python manage.py refresh_chatgpt_tokens    # every 30 min, renew ChatGPT access tokens
uv run python manage.py purge_snapshots           # daily
uv run python manage.py seed_accounts             # import LLM_PROXY_ANTHROPIC_KEYS
```

`DJANGO_DEBUG=1` is required while editing templates: with DEBUG off Django installs the
cached template loader and edits stay invisible until the worker restarts. It turns out
DEBUG=1 was not enough either: Django 5.2's `Engine` wraps every loader in
`django.template.loaders.cached.Loader` whenever it is handed `loaders=None`, *regardless of
DEBUG*. `config/settings.py` therefore sets `APP_DIRS=False` plus the uncached
`filesystem`/`app_directories` pair when DEBUG is on, and leaves the cached default for
production. Do not "simplify" that back to `APP_DIRS: True` without checking the loader list:
a dev worker serving a template cached at start up reads as "the edit did nothing".

## Module map

| Path | Responsibility |
|---|---|
| `apps/gateway/proxy.py` | The relay engine: auth, candidate loop, failover, audit. Shared by both dialects. |
| `apps/gateway/providers/*.py` | The only provider-specific code: URL, headers, request/response shaping, error envelope. |
| `apps/gateway/routing.py` | Quota strategies. Returns an **ordered candidate list**, never a single pick. |
| `apps/gateway/session.py` | Sticky-session affinity keys (prompt-cache sharing). |
| `apps/gateway/pool.py` | Per-process cache of decrypted accounts + shared version counter. |
| `apps/gateway/ratelimit.py`, `cooldown.py` | Unified quota windows and per-account parking. |
| `apps/gateway/health.py` | Verified account health: one minimal upstream request per account. |
| `apps/gateway/probe.py` | Quota probe: the same minimal request, read for its limit headers. |
| `apps/gateway/clientauth.py` | Gateway key auth with a tombstone-based revoke. |
| `apps/gateway/translate.py` | Chat Completions <-> Responses API, including the SSE filter. |
| `apps/gateway/chatgpt.py` | ChatGPT subscription credentials: read a Codex login, renew the access token, describe the account. |
| `apps/gateway/analysis.py` | All audit/analysis aggregates. No estimates, only stored rows. |
| `apps/dashboard/` | Console views, forms, charts (server-rendered SVG), templates. |
| `apps/gateway/api/` | JSON management API under `/admin/api/`. |

## Invariants that cause real bugs when broken

**Two HTTP clients, on purpose.** `upstream.client()` is a pooled `AsyncClient` bound to
the server's event loop: use it from async views only. Console buttons, management
commands and anything run through `asyncio.run` must use
`async with upstream.one_shot_client()`, because a fresh loop per call cannot touch a
pooled client's sockets (`RuntimeError: Event loop is closed`).

**Sync service calls inside async views must go through `sync_to_async`, and never
nest.** `asgiref` refuses a nested submit onto `CurrentThreadExecutor`. Services that
both query the DB and run a coroutine (`probe.probe_pool`, `health.check_pool`) select
their rows on the calling thread and then start the loop themselves.

**A ChatGPT subscription needs its own `CODEX_HOME`, and its refresh token.** Two facts
about the Codex login shape the whole ChatGPT pool. First, `codex login` revokes whatever
is signed in under the home it uses (`codex-rs/cli/src/login.rs` calls
`logout_with_revoke`, which posts the refresh token to
`https://auth.openai.com/oauth/revoke`), so logging a second account in under `~/.codex`
kills the first one with a 401. Each account therefore needs its own `CODEX_HOME`. Second,
a subscription access token lives ten days (`iat`/`exp` ten days apart), so a pasted
token dies on its own: the console accepts the whole `auth.json` so the `refresh_token`
comes with it, and `apps.gateway.chatgpt` renews the access token through
`POST https://auth.openai.com/oauth/token` (`grant_type=refresh_token`,
`client_id=app_EMoamEEZ73f0CkXaXp7hrann`, JSON body, matching
`codex-rs/login/src/oauth/client.rs`). The issuer rotates the refresh token on every
refresh, so the new one replaces the old one; the old one still works, so a failed write
is not fatal.

**A 401 on a ChatGPT account is not a dead credential.** The relay refreshes the token and
retries once before the failover logic sees the 401 (`proxy._refresh_chatgpt`), and only
parks the account when the refresh itself is refused. A refused refresh means the grant is
gone for good (`refresh_token_invalidated`, `refresh_token_reused`), and that needs a fresh
login, not a retry. The refreshed token has a new fingerprint, so the old fingerprint's
cooldown and rate-limit snapshot are dropped: the pool, the cooldown and the audit rows are
all keyed by the fingerprint, and a stale cooldown on a fingerprint nobody uses any more
would keep the account parked forever.

**Plaintext upstream tokens never leave process memory.** Redis holds a version counter,
cooldowns and rate-limit snapshots; the audit table holds `token_fingerprint` and
`token_label`. Never log, cache or render a raw token. The ChatGPT refresh token is as
sensitive as the access token: it is stored encrypted and never leaves the process except
in the request to the issuer.

**Every CRUD path ends with `pool.invalidate()`.** The proxy reads the pool from a
process cache keyed by a shared version counter. Mutating an account without bumping the
version leaves workers serving a stale pool.

**A provider and a credential type must agree.** `accounts.validate_pair()` rejects
`chatgpt_oauth` in the Anthropic pool and `oauth` in the OpenAI pool. Keep this check in
the service layer, not only in the form: the JSON API and token rotation both pass
through it.

**Proxy endpoints are `csrf_exempt`, console endpoints are not.** Callers are SDKs with a
bearer token. Anything that a browser can reach with a session cookie keeps Django's CSRF
protection; `test_csrf.py` enforces both halves.

**HTMX fragments own their feedback and their own id.** A fragment swapped with
`hx-swap="outerHTML"` must carry the same `id` it replaces
(`partials/account_status.html` renders `id="status-{{ row.id }}"`). A queued Django
message would only appear on the next full load, which reads as "nothing happened", so
fragments render a `notice` dict instead.

**Every console form posts, then redirects.** A 200 on a state change is what makes a
browser re-submit on refresh, which minted a second client key with the same name. When the
reply carries a one-time secret (the raw client key), it travels in a 5 minute signed cookie
(`views.NEW_KEY_COOKIE`), never in the URL, the session table or the rendered POST body.
`test_console.py::test_every_console_form_redirects_after_a_successful_post` guards this for
the whole console.

**`<dialog>` needs `margin: auto` spelled out.** Tailwind's preflight sets `margin: 0` on
everything, which overrides the user agent's centring rule and parks a modal in the top left
corner. `static/src/app.css` restates it and adds the open animation, which is also why
`npm run build:css` is mandatory after touching that file.

**The issued key list is paginated and filtered.** It used to render every key ever made,
which buried the live ones under a wall of revoked rows. It is now 10 rows a page
(`accounts.KEY_PAGE_SIZE`), with Active / Revoked / All tabs and the default on All: the
list is called issued keys, and a revoked key is still one the operator issued. A revoked
key can be deleted for good after `accounts.DELETE_AFTER_DAYS` (3), because its row is the
only trace that the credential existed. The owner column went under the name and the
purpose became a badge there, so the table fits without a horizontal scroll and the
actions stay reachable.

**A key's purpose decides which panel the operator gets.** Claude Code reads its endpoint
from `~/.claude/settings.json`, which wins over exported variables, so it needs the
installer; an OpenAI compatible agent (Hermes, pi, opencode) reads plain environment
variables and needs nothing else. One blob of variables for both was true but useless for
half the callers.

**A measured quota window is persisted, not only cached.** The live snapshot lives in the
cache, which is per process without Redis and is wiped by every `--reload`, so the account
card fell back to "no unified rate-limit data" minutes after a successful probe.
`snapshots.remember_capture()` writes one row per account per
`CAPTURE_INTERVAL_SECONDS`, called from the relay path (`proxy._after_success`) and from the
sync probe/health wrappers, and never from a coroutine (it touches the ORM).

**`?token=` on the management API only works with `DEBUG=1`.** URLs leak into access
logs; automation uses the `X-Admin-Token` header.

**Audit is best-effort in two layers.** A failed hand-off falls back to a synchronous
insert; a failed insert is logged and the client response is unaffected. Never let
audit failure change a relay outcome.

**Quota has one dialect per credential, and the window label comes from upstream.**
`ratelimit.WINDOW_FAMILIES` maps each family to the two stored snapshot columns:
`anthropic-ratelimit-unified-*` (5h and 7d), `x-ratelimit-*` (per-minute platform budgets),
`x-codex-*` (subscription windows; a free ChatGPT plan reports 30 days). Never label a
window from the column the number happens to be stored in: `window_label()` prefers
`window_minutes`, which is why a 43200 minute window reads "30d" and not "5h". A window the
snapshot does not hold is not rendered either, so a plan without a second window gets no
empty meter. `active_family()` picks the family from the snapshot, or from `auth_type` when
no live data exists yet.

**A probe never guesses a model id.** `probe.probe_models()` orders candidates as
observed (history in `proxy_call`) then the provider's own catalog (Anthropic
`GET /v1/models`, OpenAI and Codex `GET /models`, cached per account under
`GATEWAY_MODEL_CATALOG_TTL_SECONDS`) then `GATEWAY_PROBE_MODEL_*`. The Codex catalog is
ranked by its own `visibility` (`list` before `hide`). Hardcoding an id gets refused:
`The 'gpt-5-codex' model is not supported when using Codex with a ChatGPT account`.

**A refused model is `misconfigured`, not `unhealthy`, and never parks a cooldown.**
`upstream.is_model_rejection()` spots the refusal (`model_not_found`, `not_found_error`,
"model ... not supported"); `health.classify()` maps it to `HealthStatus.MISCONFIGURED`.
Treating it as a dead credential hides a working account from routing and lies in the UI.

**Model access for a subscription token is decided by the client, and the markers live in
the body.** Verified with one `sk-ant-oat01...` token and `claude-sonnet-5-5`: Claude Code
2.1.311 answered 200 talking to `api.anthropic.com` directly, and 200 through this gateway
(`--setting-sources ""` is required, or the machine's `~/.claude/settings.json` wins and the
request never arrives), while Hermes and a minimal curl got the third-party 400 or a bare 429.
The gate is one line of the client's own body, narrowed by bisection against `api.anthropic.com`:
a minimal request gets 200 for `claude-sonnet-5-5` when it carries
`system: [{"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent
SDK."}]` and a bare 429 without it, with `anthropic-beta: oauth-2025-04-20` alone (the Claude
Code beta list is not required, and Claude Code's `x-anthropic-billing-header` line is not the
gate either: removing it keeps the 200). Headers are irrelevant: the full Claude Code header
set, our own set, and each added header individually all return 200, and `metadata` or `tools`
without the declaration do not help. `providers/anthropic.py:adapt_request` forwards the body
untouched, so the declaration a client sends is the one upstream sees, and Claude Code through
this gateway keeps every model. Never add that declaration for a client that did not send it:
it is how Anthropic attributes usage, and injecting it would report a third-party agent's
traffic as Claude Code's, which is exactly what the extra-usage policy exists to separate.

**A `429` without a single quota header is also just a refused request.**
`ratelimit.has_quota_evidence()` is the single test for that, used by the probe
(`probe.retry_with_another_model()`, so a probe walks on instead of reporting `limited`) and
by the relay (`proxy._park_or_blame()`, so the account is not parked). The Claude pool answers
a bare 429 for a model id the token may not use: `claude-opus-4-6` came back
`429 {"error":{"type":"rate_limit_error","message":"Error"}}` with only `request-id`, while
the quota it did report said `5h-status: allowed, 5h-utilization: 0.0` and
`claude-haiku-4-5-20251001` answered 200 with 12 limit headers a second later. `retry-after`
or any of `anthropic-ratelimit-*` / `x-ratelimit-*` / `x-codex-*` counts as evidence and
parks the account as before. The relay also stops inventing a `retry-after` from the random
fallback cooldown (`_retry_after_seconds(parked)`, no cooldown, no `retry-after`), because
"retry in 424s" for a model the plan simply does not include made a healthy pool look dead.
`send_probe` remembers the model that answered (`probe.remember_model`,
`gw:probe:model:{fingerprint}`), so the next check is one request.

**A model every account refused is dropped from the listing, per client class, and admitted
back on a 200.** The provider catalog is not a plan statement, so `entitlement` keeps a
per-account set of ids that answered a bare 429 or the "Third-party apps now draw from your
extra usage" 400, keyed by client class (`cli` or `third_party`). `views.models.
_refused_by_every_owner()` drops an id only when *every* account that listed it refused it
**for the caller's class**: Anthropic's third-party policy does not apply to its own client,
so a Hermes refusal must not hide the model from Claude Code. Both halves matter: the list
says what works, and a plan upgrade or an extra-usage top-up needs no operator action
because a 200 clears the entry (`proxy._after_success` calls `entitlement.admit`).

**The client class is decided by the body, not by a header the caller chose.** The class
decides what the *other* callers see, so a caller that could pick it could hide a model
from the real Claude Code with one spoofed request. Anthropic itself gates model access on
the declaration in `system` (`"You are a Claude agent, built on Anthropic's Claude Agent
SDK."`), so that is the signal the gateway reads: `entitlement.body_declares_cli(body)`.
`claude-cli/...` and `x-app: cli` are still read as a hint, but a refusal is only recorded
against the `cli` class when the body carries the declaration, or when the provider itself
named the caller a third party (`entitlement.stated_client_class`, which outranks the
client's claim). The listing is a GET with no body, so a caller claiming `cli` there must
carry a client key (`views.models._calling_class`), because the list is what decides what a
caller may see.

**The management API's CSRF protection depends on how the caller authenticated.** The views
are `csrf_exempt` so the `X-Admin-Token` caller (which has no cookie) is not turned away,
but a session cookie rides along on every request, so a page on another site could make the
operator's browser write to the gateway. `api_login_required` therefore applies Django's own
CSRF check to the session path and not to the token path (`_reject_without_csrf_token`).
Do not "simplify" that back to a blanket `csrf_exempt`: `test_api_csrf.py` guards both
halves.

**A refresh of the model listing needs a client key.** `?refresh=1` re-reads every provider
catalog, one upstream request per account, and the listing itself is public. Without a key
that endpoint was a way to make the gateway call upstream as fast as the caller could ask,
with the operator's credentials and against the provider's rate limit. A plain listing
stays public (`test_models_endpoint.py::test_a_refresh_needs_a_key_because_it_costs_an_
upstream_call`).

**The Codex endpoint only answers a stream, with at least 16 output tokens.** A probe for
`chatgpt_oauth` sends `stream: true` and `max_output_tokens: 16`
(`probe.CHATGPT_MIN_OUTPUT_TOKENS`), and `_post_probe` drops the stream as soon as the
status line arrives so no completion is pulled. A plain `max_tokens: 1` body gets
`400 {"detail":"Stream must be set to true"}`.

**The model list is the provider's, and internal models are not advertised.**
`/api/v1/models` reads each account's catalog with that account's token
(`probe.fetch_catalog_entries`), so an id is only offered when a credential in the pool is
entitled to it. Entries keep the provider's `display_name` / `created` / `created_at` and
carry `source` (`catalog`, `observed`, `default`); the settings defaults are only a fallback
for a provider that answered nothing, and they never get an invented timestamp. Entries with
`visibility: "hide"` on a ChatGPT account (`gpt-reserve`, `codex-auto-review`) are dropped
even though an explicit request for one still works: they are not a choice to advertise.

**The Codex catalog is gated by client version, so the version is learned, not guessed.**
`client_version` is required, and a stale value silently hides current models: with `0.0.0`
the same token gets a list without `gpt-6-luna`. The version has three sources, in order
(`apps/gateway/clientversion.py`): what the account's own client reported (the
`codex_cli_rs/x.y.z` user agent of every relayed request, per account, in
`cache.KEY_CHATGPT_VERSION`), then the newest published release (the npm registry, looked up
by `manage.py refresh_cli_versions` on the hourly cron tick, cached in
`cache.KEY_CLI_LATEST`), then `GATEWAY_CHATGPT_CLIENT_VERSION`. The middle source is why the
version is not a constant: a hardcoded default goes stale, and a stale version hides the
models the plan does include, with no operator action to notice. The lookup is in the
scheduled work and never in the relay path, because the relay must not wait on a second
provider.

**The extra-usage policy is stated upstream and captured, not guessed.**
`anthropic-ratelimit-unified-overage-status` (plus `-overage-disabled-reason`) says whether a
subscription token may spend beyond its plan windows; this account reports `rejected
(org_level_disabled)`, which is why "Third-party apps now draw from your extra usage" is final
for big models on a proxied agent. `ratelimit.parse_anthropic` stores both as **flat strings**
(`overage_status`, `overage_reason`), never as a dict: every window reader (`window_keys`,
`max_utilization`, `is_stale`) treats a dict value as a meter and would render one.
`ratelimit.overage_label()` reads it back into the refusal message so the client sees the real
cause instead of "rate limited". A subscription token is also probed with the cheap model
first (`probe.probe_models`, unless the operator named one): the windows are per account, not
per model, so the bigger id only buys a refusal.

**The installer writes a profile, never somebody's `settings.json`.** Claude Code reads its
endpoint from the `env` block of `~/.claude/settings.json`, and that file **wins over exported
variables** (verified: `ANTHROPIC_BASE_URL=... claude -p` still used the file's value, while
`claude --settings <file>` won). So `views/install.py` serves a script that writes
`~/.config/open-gateway/claude-code.json` and a `claude-gw` wrapper which loads it with
`--settings`; a machine that already points `claude` at another proxy keeps working, and only
`claude-gw` uses the gateway. The token check asks for
`/api/v1/models?provider=anthropic`, because the listing is scoped by caller headers and a plain
`Authorization` bearer gets the ChatGPT catalog, which would leave the model aliases empty and
send Claude Code's own `sonnet`/`opus` aliases wherever the machine mapped them.

**Any base URL the client was given must work.** Clients append their own suffix to the base
they were handed, and people paste whatever an older snippet said, so a base of
``.../api/v1`` plus Anthropic's ``/v1/messages`` becomes ``/api/v1/v1/messages``. That was a
404 that read as a broken gateway (Hermes: probe a base, then append the path of the detected
mode). `apps.gateway.middleware.RelayPathAliases` collapses any run of ``/v1`` segments, with
or without a leading ``/api``, onto the canonical ``/api/v1/*`` surface, and `config/urls.py`
lists that surface once. A rewrite, not a redirect: a POST keeps its body and costs one round
trip. The bare suffixes (``/messages``, ``/chat/completions``, ``/models``) map too, so the
host alone is a valid base for both SDKs.

**The model list answers a probe even with an unknown key.** The list is public by design, and
a client that probes before the operator pasted a key must not be told "not detected":
`views.models._note_unknown_key` logs the prefix and serves it. The relay still answers 401 and
names the ``gw_`` prefix, so a wrong key fails loudly on the first real request instead of
looking like a connection problem.

**The model list is scoped to the caller's surface.** One list carrying both pools invited an
OpenAI shaped client (Hermes, any OpenAI SDK) to pick a Claude id and get refused at relay.
`views.models.calling_pool` decides from headers, not from the path, because an Anthropic base
of ``.../api`` and an OpenAI base of ``.../api/v1`` both ask for ``/api/v1/models``: Anthropic
clients always send ``anthropic-version`` (plus ``x-api-key`` when keyed), OpenAI clients send
only ``Authorization``, and a caller with neither sees everything. ``?provider=all``
(or ``anthropic``/``openai``) overrides it.

**The model decides the pool, not only the endpoint.** `routing.provider_for_model` answers from
the `gw:models:owners` map that every catalog read accumulates (then from the id prefix), and
`proxy.handle` refuses a mismatch with a 400 naming the correct surface instead of relaying it
to the wrong pool: the ChatGPT pool answers a Claude id with ``The 'claude-...' model is not
supported when using Codex with a ChatGPT account``, which blames the credential for a routing
mistake. Because the pool is chosen first, every strategy (round robin included) only rotates
accounts inside that pool. There is no cross dialect translation: an OpenAI body cannot become
an Anthropic Messages request here.

**A Codex account refuses three innocent looking things.** `store` that is not `false`, a
string ``input``, and any request without ``stream``. `providers.openai.adapt_request` forces
``store: false`` and ``stream: true`` and wraps a string input, and ``collect_stream`` folds the
SSE back into one JSON document from the terminal ``response.completed`` event, so a non
streaming client still gets JSON. Do not remove the ``collect_stream`` hook in
``proxy._relay_json``: without it the client receives raw SSE labelled ``application/json``.

**The installer is a template, and it never carries a secret.** `/install.sh` and
`/install.ps1` are rendered with `GATEWAY_PUBLIC_URL` (or the request host) baked in, because
a static file cannot know where the gateway lives. The client key is a flag from the caller,
never embedded in the served script; `test_install.py` runs the real script against a stub
gateway and asserts it writes a working wrapper, refuses a rejected token, and touches
nothing under `--print`.

## Testing conventions

- No network, no Redis. `apps/gateway/tests/conftest.py` clears the LocMem cache per test
  and patches both `upstream.client` and `upstream.one_shot_client` with a scripted
  `MockTransport` (`upstream_mock`).
- Streaming tests need `@pytest.mark.django_db(transaction=True)`; the relay writes audit
  rows from another thread and sqlite locks the table inside a normal test transaction.
- Password hashing runs on MD5 in tests. Do not assert on hashing.
- Use the fixtures: `make_account`, `client_key`, `auth_header`, `upstream_mock`.
  `make_account()` returns an ORM row, `pool.get_account(...)` a decrypted `PoolAccount`.
- A route in `upstream_mock` is consumed once unless `repeat=True`; assert on
  `upstream_mock.last_request()` or `request.url.host` to prove which account served.
- Call a fixture that creates data even if the body reads fine: taking `make_account` as
  an argument does not create an account.

## UI conventions

- Tailwind v4, `static/src/app.css` in, `static/css/app.css` out. Rebuild after changing
  classes; new utilities do not exist until then.
- No `|safe` in templates. SVG is the only `mark_safe` path and it escapes interpolated
  labels (`charts._escape`).
- Badge tone filters return the tone only (`ok`/`warn`/`fail`/`neutral`); templates spell
  the class as `badge badge-{{ ... }}`.
- Charts are drawn on the server: no client chart library, every chart ships a
  title element and a "numbers behind this chart" table, and the SVG must not use
  `preserveAspectRatio="none"` (it stretches the axis labels).
- Copy rules: no em dash, no exclamation marks, no "seamless/powerful/robust". Say what
  the number is and where it came from. Empty states name the next action.
- Copy buttons are the one control that needs JS: the element carries
  `data-copy-target` plus `data-copy-label`/`data-copy-done`/`data-copy-failed`, a
  `[data-copy-status]` sibling announces the outcome, and the source value keeps
  `select-all` so it can still be copied by hand.

## Where to add things

- **New endpoint**: dialect method in `providers/`, view in `views/` with `@csrf_exempt`,
  route in `config/urls.py`, then a test in `apps/gateway/tests/test_proxy_*.py`.
- **New strategy**: value in `RoutingStrategy`, an `_order_*` function in `routing.py`
  returning the full candidate list, a branch in `select_candidates`, a row in the
  routing page `<dl>`, and tests in `test_routing.py`.
- **New scheduled job**: a management command in
  `apps/gateway/management/commands/`, a tick in `docker/cron.sh`, and a fixture-free test
  that calls it through `call_command`.
- **New console page**: view in `apps/dashboard/views.py` (`@login_required`), route in
  `apps/dashboard/urls.py`, template under `templates/dashboard/`, nav entry in
  `context.py`, and a render test in `apps/dashboard/tests/test_console.py`.