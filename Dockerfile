# syntax=docker/dockerfile:1.7
# Open Gateway: proxy + console in one image.
#
# The image is built in two stages so the runtime carries no build tooling: the builder
# resolves dependencies with uv into a self contained virtualenv, the runtime copies that
# virtualenv and the source, and nothing else. The Node toolchain is not needed here, the
# compiled stylesheet is committed.

# --- builder ---------------------------------------------------------------
FROM python:3.13-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app

RUN pip install --no-cache-dir uv==0.13.7

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# --- runtime ---------------------------------------------------------------
FROM python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:${PATH}" \
    DJANGO_SETTINGS_MODULE=config.settings \
    PORT=8000

# A non-root user with no shell: the service never needs one.
RUN groupadd --system --gid 1001 gateway \
    && useradd --system --uid 1001 --gid gateway --no-create-home gateway

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# The source and the templates: a slim layer with no rebuild step, so the image can be
# rebuilt without the dependency resolution running again.
COPY --chown=gateway:gateway config config
COPY --chown=gateway:gateway apps apps
COPY --chown=gateway:gateway docker docker
COPY --chown=gateway:gateway static static
COPY --chown=gateway:gateway manage.py manage.py
COPY --chown=gateway:gateway pyproject.toml pyproject.toml

# The compiled stylesheet is committed, so no Node toolchain is needed here.
RUN python manage.py collectstatic --noinput \
    && chmod +x /app/docker/entrypoint.sh /app/docker/cron.sh \
    && chown -R gateway:gateway /app/staticfiles

USER gateway

EXPOSE 8000

# The health check runs on the interpreter that is already in the image, so the image
# needs no curl and no extra package layer.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT','8000')}/healthz\",timeout=4)" || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
