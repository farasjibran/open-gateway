#!/bin/sh
# The scheduled work, as plain management commands. No broker to operate.
#
# One tick every SNAPSHOT_EVERY seconds (default 300):
#   * snapshot_tokens  every tick        -> 5 minutes
#   * probe_tokens     every third tick  -> 15 minutes
#   * check_health     every second tick -> 10 minutes
#   * refresh_cli_versions every twelfth tick -> 1 hour
#   * refresh_chatgpt_tokens every sixth tick -> 30 minutes
#   * purge_snapshots  once a day at 01:30
set -e

SNAPSHOT_EVERY="${SNAPSHOT_EVERY:-300}"
tick=0

trap 'exit 0' TERM INT

# The schema is owned by the web container's migration step; wait for it rather than
# racing it.
until python manage.py showmigrations gateway >/dev/null 2>&1; do
  echo "waiting for the database"
  sleep 3
done

while true; do
  python manage.py snapshot_tokens || echo "snapshot_tokens failed"

  if [ $((tick % 3)) -eq 0 ]; then
    python manage.py probe_tokens || echo "probe_tokens failed"
  fi

  if [ $((tick % 2)) -eq 0 ]; then
    python manage.py check_health || echo "check_health failed"
  fi

  # The newest published CLI releases. The Codex catalog is gated by that generation, so a
  # stale version hides the models the plan does include.
  if [ $((tick % 12)) -eq 0 ]; then
    python manage.py refresh_cli_versions || echo "refresh_cli_versions failed"
  fi

  # A ChatGPT access token lives ten days. Renewing it before it expires keeps the account
  # alive without the operator pasting a fresh login.
  if [ $((tick % 6)) -eq 0 ]; then
    python manage.py refresh_chatgpt_tokens || echo "refresh_chatgpt_tokens failed"
  fi

  if [ "$(date +%H:%M)" = "01:30" ]; then
    python manage.py purge_snapshots || echo "purge_snapshots failed"
  fi

  tick=$((tick + 1))

  # Sleep in the background and wait, so a stop signal interrupts immediately.
  sleep "$SNAPSHOT_EVERY" &
  wait $!
done
