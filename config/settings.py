"""Django settings for the Open Gateway service.

Every deployment knob is read from the environment with a working default so the
project boots with zero configuration for local development.
"""

from __future__ import annotations

import os
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.environ.get(name, "")
    items = [item.strip() for item in raw.replace("\n", ",").split(",")]
    return [item for item in items if item] or list(default or [])


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-secret-key")
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", ["*"] if DEBUG else [])
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "whitenoise.runserver_nostatic",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "apps.gateway",
    "apps.dashboard",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # Before CommonMiddleware, so a normalised path is what gets resolved.
    "apps.gateway.middleware.RelayPathAliases",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        # APP_DIRS cannot be combined with an explicit loader list, and in development the
        # loaders ARE explicit. Django 5.2's Engine wraps every loader in
        # django.template.loaders.cached.Loader whenever it is handed ``loaders=None``, so a
        # DEBUG run was serving templates cached at worker start: an edited installer, page
        # or fragment stayed invisible until a restart, which read as "the edit did nothing".
        # Development gets the uncached pair back; production keeps the cached default.
        "APP_DIRS": not DEBUG,
        "OPTIONS": {
            **({
                "loaders": [
                    "django.template.loaders.filesystem.Loader",
                    "django.template.loaders.app_directories.Loader",
                ]
            } if DEBUG else {}),
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.dashboard.context.navigation",
            ],
        },
    },
]

DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{BASE_DIR / 'db.sqlite3'}")

#: Postgres connections are pooled per worker process. A worker that keeps a connection
#: open for an hour holds one Postgres backend for an hour, so the pool is small and the
#: connections are recycled. ``CONN_HEALTH_CHECKS`` drops a connection the server closed
#: while it was idle, which otherwise surfaces as a random 500 on the first request after
#: a quiet period.
_db_options: dict[str, object] = {}
if DATABASE_URL.startswith("postgres"):
    _db_options = {
        "pool": {
            "min_size": env_int("DATABASE_POOL_MIN_SIZE", 1),
            "max_size": env_int("DATABASE_POOL_MAX_SIZE", 8),
            "timeout": env_int("DATABASE_POOL_TIMEOUT", 10),
            "max_idle": env_int("DATABASE_POOL_MAX_IDLE", 60),
        },
        "connect_timeout": env_int("DATABASE_CONNECT_TIMEOUT", 10),
        "options": f"-c statement_timeout={env_int('DATABASE_STATEMENT_TIMEOUT', 60_000)}",
    }

DATABASES = {
    "default": dj_database_url.parse(
        DATABASE_URL,
        conn_max_age=env_int("DATABASE_CONN_MAX_AGE", 60),
        conn_health_checks=True,
    )
}
if _db_options:
    # dj_database_url has no parameter for the driver options, so they are merged in here.
    DATABASES["default"]["OPTIONS"] = {**DATABASES["default"].get("OPTIONS", {}), **_db_options}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "Asia/Jakarta")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
# In development the collected static tree does not exist yet; serve from the finders.
WHITENOISE_AUTOREFRESH = DEBUG
WHITENOISE_USE_FINDERS = DEBUG
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Hardening. Cookie flags follow DEBUG; HSTS and the HTTPS redirect stay opt-in
# because the console is normally reached over a private network or behind a TLS
# terminator that already handles both.
# ---------------------------------------------------------------------------

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_COOKIES = env_bool("DJANGO_SECURE_COOKIES", not DEBUG)
SESSION_COOKIE_SECURE = SECURE_COOKIES
CSRF_COOKIE_SECURE = SECURE_COOKIES
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
X_FRAME_OPTIONS = "DENY"
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", False)
SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 0)
SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_SECONDS > 0
SECURE_HSTS_PRELOAD = SECURE_HSTS_SECONDS > 0

# ---------------------------------------------------------------------------
# Gateway: cache / state layer
# ---------------------------------------------------------------------------

REDIS_URL = os.environ.get("REDIS_URL", "")
if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "TIMEOUT": 300,
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "open-gateway",
        }
    }

SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"

# ---------------------------------------------------------------------------
# Gateway: proxy + pooling behaviour
# ---------------------------------------------------------------------------

# Master key for encrypting upstream account tokens at rest (base64, 32 bytes).
# When unset the key is derived from SECRET_KEY so local dev works out of the box.
GATEWAY_ENCRYPTION_KEY = os.environ.get("GATEWAY_ENCRYPTION_KEY", "")

# Client API key cache in front of the DB lookup.
GATEWAY_KEY_CACHE_SECONDS = env_int("GATEWAY_KEY_CACHE_SECONDS", 60)
GATEWAY_KEY_TOUCH_SECONDS = env_int("GATEWAY_KEY_TOUCH_SECONDS", 300)

# Active account pool cache. Tokens stay in process memory only, never in Redis.
GATEWAY_POOL_CACHE_SECONDS = env_int("GATEWAY_POOL_CACHE_SECONDS", 30)

# Sticky session affinity (prompt-cache sharing). A conversation keeps the account that
# first served it for this long, so the upstream prompt cache actually hits.
GATEWAY_STICKY_TTL_SECONDS = env_int("GATEWAY_STICKY_TTL_SECONDS", 1800)

# Cooldown clamp window for an account hit by a failover error.
GATEWAY_COOLDOWN_MIN_SECONDS = env_int("GATEWAY_COOLDOWN_MIN_SECONDS", 10)
GATEWAY_COOLDOWN_MAX_SECONDS = env_int("GATEWAY_COOLDOWN_MAX_SECONDS", 86400)
GATEWAY_COOLDOWN_FALLBACK_RANGE = (
    env_int("GATEWAY_COOLDOWN_FALLBACK_MIN", 300),
    env_int("GATEWAY_COOLDOWN_FALLBACK_MAX", 900),
)

# Upstream HTTP timeouts. Read timeout is long because one Claude Code turn can
# stream for many minutes.
GATEWAY_UPSTREAM_TIMEOUT = {
    "connect": env_int("GATEWAY_CONNECT_TIMEOUT", 15),
    "read": env_int("GATEWAY_READ_TIMEOUT", 1800),
    "write": env_int("GATEWAY_WRITE_TIMEOUT", 60),
    "pool": env_int("GATEWAY_POOL_TIMEOUT", 15),
}

#: Upstream connection pool per worker. Every open stream occupies one connection, so the
#: number has to match how many turns may be in flight at once, not how many requests
#: arrive per second.
GATEWAY_UPSTREAM_MAX_CONNECTIONS = env_int("GATEWAY_UPSTREAM_MAX_CONNECTIONS", 200)
GATEWAY_UPSTREAM_MAX_KEEPALIVE = env_int("GATEWAY_UPSTREAM_MAX_KEEPALIVE", 50)

GATEWAY_ANTHROPIC_BASE_URL = os.environ.get("GATEWAY_ANTHROPIC_BASE_URL", "https://api.anthropic.com")
GATEWAY_OPENAI_BASE_URL = os.environ.get("GATEWAY_OPENAI_BASE_URL", "https://api.openai.com/v1")
GATEWAY_CHATGPT_BASE_URL = os.environ.get(
    "GATEWAY_CHATGPT_BASE_URL", "https://chatgpt.com/backend-api/codex"
)
GATEWAY_ANTHROPIC_VERSION = os.environ.get("GATEWAY_ANTHROPIC_VERSION", "2023-06-01")
GATEWAY_OPENAI_OAUTH_BETA = os.environ.get("GATEWAY_OPENAI_OAUTH_BETA", "responses=experimental")

# Audit row writes. Async means "hand off to a worker thread, fall back to a
# synchronous write when that fails".
GATEWAY_AUDIT_ASYNC = env_bool("GATEWAY_AUDIT_ASYNC", True)

# Scheduled work (see apps/gateway/management/commands/).
GATEWAY_SNAPSHOT_ENABLED = env_bool("GATEWAY_SNAPSHOT_ENABLED", True)
GATEWAY_PROBE_ENABLED = env_bool("GATEWAY_PROBE_ENABLED", True)
GATEWAY_SNAPSHOT_RETENTION_DAYS = env_int("GATEWAY_SNAPSHOT_RETENTION_DAYS", 14)
GATEWAY_PROBE_TIMEOUT_SECONDS = env_int("GATEWAY_PROBE_TIMEOUT_SECONDS", 15)

# Real health check: one minimal request per account, outside the request path.
GATEWAY_HEALTH_ENABLED = env_bool("GATEWAY_HEALTH_ENABLED", True)
GATEWAY_HEALTH_TIMEOUT_SECONDS = env_int("GATEWAY_HEALTH_TIMEOUT_SECONDS", 12)
GATEWAY_HEALTH_STALE_SECONDS = env_int("GATEWAY_HEALTH_STALE_SECONDS", 600)

#: Probe model per pool, used only when the provider catalog cannot be read.
#: A health check asks the provider for the model list first (Anthropic ``GET /v1/models``,
#: OpenAI ``GET /models``, ChatGPT ``GET /models`` on the Codex backend) and prefers a
#: model the account already answered with, so these are a safety net, not the plan.
GATEWAY_PROBE_MODEL_ANTHROPIC = os.environ.get("GATEWAY_PROBE_MODEL_ANTHROPIC", "claude-haiku-4-5")
GATEWAY_PROBE_MODEL_OPENAI = os.environ.get("GATEWAY_PROBE_MODEL_OPENAI", "gpt-4o-mini")
GATEWAY_PROBE_MODEL_CHATGPT = os.environ.get("GATEWAY_PROBE_MODEL_CHATGPT", "")
#: Model catalog cache and the client version the Codex catalog asks for. The version is
#: required and it decides the answer: asked with a stale one, the same token gets a catalog
#: without the current models (``gpt-6-luna`` only appears from 1.0.0 on). What the account's
#: own client reported in real traffic wins over this default, and the newest published
#: release wins over this default too (see ``apps.gateway.clientversion``), so this value is
#: the last resort: a gateway that cannot reach the registry.
GATEWAY_CHATGPT_CLIENT_VERSION = os.environ.get("GATEWAY_CHATGPT_CLIENT_VERSION", "1.0.0")
#: How long a looked up CLI release is trusted. A release per day is plenty.
GATEWAY_CLI_VERSION_TTL_SECONDS = env_int("GATEWAY_CLI_VERSION_TTL_SECONDS", 6 * 60 * 60)
#: Whether the scheduled work may look up the newest published CLI releases. Off means
#: the gateway only uses the versions it learns from real traffic.
GATEWAY_CLI_VERSION_ENABLED = env_bool("GATEWAY_CLI_VERSION_ENABLED", True)
GATEWAY_MODEL_CATALOG_TTL_SECONDS = int(
    os.environ.get("GATEWAY_MODEL_CATALOG_TTL_SECONDS", str(6 * 60 * 60))
)

# ChatGPT subscription credentials (see apps/gateway/chatgpt.py).
#: The issuer that mints a new access token from a refresh token.
GATEWAY_CHATGPT_TOKEN_URL = os.environ.get(
    "GATEWAY_CHATGPT_TOKEN_URL", "https://auth.openai.com/oauth/token"
)
GATEWAY_CHATGPT_TIMEOUT_SECONDS = float(
    os.environ.get("GATEWAY_CHATGPT_TIMEOUT_SECONDS", "20")
)
#: Where the per-account Codex homes live. Each account needs its own home, because
#: `codex login` revokes whatever is logged in under the home it uses: logging the second
#: account in under ~/.codex kills the first one. Point this at a directory that holds
#: one subdirectory per account, e.g. ~/.config/open-gateway/codex-homes.
GATEWAY_CHATGPT_CODEX_HOMES = os.environ.get(
    "GATEWAY_CHATGPT_CODEX_HOMES", "~/.config/open-gateway/codex-homes"
)
#: Whether the scheduled work may refresh ChatGPT access tokens. Off means the pool only
#: refreshes when a request hits a 401.
GATEWAY_CHATGPT_REFRESH_ENABLED = env_bool("GATEWAY_CHATGPT_REFRESH_ENABLED", True)
#: How long the merged ``/api/v1/models`` answer is reused. Short, because the listing is
#: read by clients at start up and a stale id costs a rejected request.
GATEWAY_MODEL_INDEX_TTL_SECONDS = env_int("GATEWAY_MODEL_INDEX_TTL_SECONDS", 300)

#: How long a model an account refused (a 429 carrying no quota data at all) stays out of
#: that pool's listing. Long enough that a client restarting does not pick it again, short
#: enough that a plan upgrade is picked up without an operator touching anything.
GATEWAY_MODEL_REFUSAL_TTL_SECONDS = env_int("GATEWAY_MODEL_REFUSAL_TTL_SECONDS", 6 * 60 * 60)

#: Public base URL for links handed to clients (the installer command). Empty = derive it
#: from the incoming request, which is wrong behind a TLS terminating proxy.
GATEWAY_PUBLIC_URL = os.environ.get("GATEWAY_PUBLIC_URL", "").rstrip("/")

#: Shown by the installer and the console footer.
GATEWAY_VERSION = os.environ.get("GATEWAY_VERSION", "0.1")

# Admin JSON API token for non-interactive callers. Empty = session auth only.
GATEWAY_ADMIN_API_TOKEN = os.environ.get("GATEWAY_ADMIN_API_TOKEN", "")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "gateway": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "gateway"},
    },
    "root": {"handlers": ["console"], "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO")},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}
