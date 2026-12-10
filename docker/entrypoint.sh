#!/bin/sh
# Migrate, then serve over ASGI. ASGI matters: the streaming relay must not be buffered.
#
# The migration runs once, in the web container, before the workers come up. The cron
# container waits for the schema to exist instead of migrating itself, so two containers
# never try to apply the same migration at the same time.
set -e

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
  python manage.py migrate --noinput
fi

# --workers: one process per core, capped, because every worker holds its own pool cache
# and its own Redis connection. --limit-concurrency keeps a burst from queueing forever:
# the client gets a 503 it can retry instead of waiting past its own timeout.
# --limit-max-requests recycles a worker every few thousand requests, which bounds the
# memory a long lived stream can hold.
exec uvicorn config.asgi:application \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --workers "${WEB_CONCURRENCY:-2}" \
  --http "${WEB_HTTP:-httptools}" \
  --backlog "${WEB_BACKLOG:-2048}" \
  --limit-concurrency "${WEB_LIMIT_CONCURRENCY:-512}" \
  --limit-max-requests "${WEB_LIMIT_MAX_REQUESTS:-10000}" \
  --limit-max-requests-jitter 100 \
  --timeout-keep-alive "${WEB_KEEP_ALIVE:-75}" \
  --no-server-header \
  --no-access-log
