{% autoescape off %}#!/usr/bin/env bash
#
# open-gateway installer for Claude Code.
#
#   curl -fsSL {{ base_url }}/install.sh | bash -s -- --token gw_xxx
#
# Run with --help for the flags, or --print to see the plan without writing anything.
# Everything it touches is reversible, and none of it is ~/.claude/settings.json: the
# gateway settings live in their own file, loaded by the wrapper with --settings. A plain
# `claude` keeps pointing wherever it already pointed.

set -euo pipefail

VERSION="{{ version }}"
GATEWAY_URL="${OPEN_GATEWAY_URL:-{{ base_url }}}"
TOKEN="${OPEN_GATEWAY_TOKEN:-}"
MODEL=""
INSTALL_CLAUDE=1
CONFIGURE_CLAUDE=1
ASSUME_YES=0
DRY_RUN=0

WRAPPER_DIR="${HOME}/.local/bin"
WRAPPER="${WRAPPER_DIR}/claude-gw"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/open-gateway"
PROFILE="${CONFIG_DIR}/claude-code.json"

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
open-gateway installer for Claude Code

  --token <gw_...>  client key from the gateway console (required, or OPEN_GATEWAY_TOKEN)
  --url <url>       gateway base URL (default: the gateway this script came from)
  --model <id>      pin Claude Code to one model (default: whatever Claude Code picks)
  --no-install      never install Claude Code, fail if it is missing
  --no-configure    only write the claude-gw wrapper, no settings profile
  --yes             no questions, for scripts and provisioning
  --print           show what would happen, write nothing
  --help            this text
USAGE
}

# Questions are read from the terminal, never from stdin: when this script arrives through
# a pipe, stdin is the script itself.
confirm() {
  if [ "$ASSUME_YES" = 1 ]; then return 0; fi
  [ -r /dev/tty ] || return 0
  printf '%s [y/N] ' "$1"
  read -r answer < /dev/tty || return 0
  case "$answer" in y | Y | yes | YES) return 0 ;; *) return 1 ;; esac
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --token | -t)
      [ "$#" -ge 2 ] || die "--token needs a value"
      TOKEN="$2"
      shift 2
      ;;
    --url | -u)
      [ "$#" -ge 2 ] || die "--url needs a value"
      GATEWAY_URL="$2"
      shift 2
      ;;
    --model | -m)
      [ "$#" -ge 2 ] || die "--model needs a value"
      MODEL="$2"
      shift 2
      ;;
    --no-install)
      INSTALL_CLAUDE=0
      shift
      ;;
    --no-configure)
      CONFIGURE_CLAUDE=0
      shift
      ;;
    --yes | -y)
      ASSUME_YES=1
      shift
      ;;
    --print)
      DRY_RUN=1
      shift
      ;;
    --help | -h)
      usage
      exit 0
      ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

GATEWAY_URL="${GATEWAY_URL%/}"

if [ -z "$TOKEN" ] && [ -r /dev/tty ]; then
  printf 'client key (gw_...): '
  read -r TOKEN < /dev/tty || TOKEN=""
fi
[ -n "$TOKEN" ] || die "no token. Create a client key in the gateway console, then rerun with --token gw_xxx"
case "$TOKEN" in
  gw_*) ;;
  *) warn "that does not look like a client key, which starts with gw_" ;;
esac
command -v curl >/dev/null 2>&1 || die "curl is required"

say "open-gateway ${VERSION} -> ${GATEWAY_URL}"

# 1. Prove the token before writing anything. A typo should fail here, not inside Claude Code.
say "checking the gateway ..."
probe_file="$(mktemp)"
trap 'rm -f "$probe_file"' EXIT
# Claude Code is an Anthropic shaped client, and the listing is scoped by the caller's
# headers: without them the answer is the ChatGPT catalog and the aliases below would come
# out empty. ``?provider=anthropic`` asks for the pool this CLI belongs to.
status="$(curl -sS -o "$probe_file" -w '%{http_code}' \
  -H "Authorization: Bearer ${TOKEN}" \
  "${GATEWAY_URL}/api/v1/models?provider=anthropic" || true)"
CATALOG_JSON=""
case "$status" in
  200)
    CATALOG_JSON="$(cat "$probe_file" 2>/dev/null || true)"
    offered="$( { grep -o '"id"' "$probe_file" || true; } | wc -l | tr -d ' ')"
    say "token accepted, ${offered} models offered"
    ;;
  401 | 403) die "the gateway rejected this token (HTTP ${status}). Check the key, or ask your operator for a new one." ;;
  000) die "cannot reach ${GATEWAY_URL}. Check the URL and your network." ;;
  *) warn "the gateway answered HTTP ${status}, continuing anyway" ;;
esac

# 2. Claude Code itself.
if command -v claude >/dev/null 2>&1; then
  say "Claude Code found at $(command -v claude)"
elif [ "$INSTALL_CLAUDE" = 0 ]; then
  die "Claude Code is not on PATH and --no-install was given"
else
  command -v npm >/dev/null 2>&1 \
    || die "Claude Code is not installed and npm is missing. Install Node.js 18 or newer first."
  if [ "$DRY_RUN" = 1 ]; then
    say "would run: npm install -g @anthropic-ai/claude-code"
  elif confirm "install Claude Code globally with npm?"; then
    say "installing Claude Code ..."
    npm install -g @anthropic-ai/claude-code
  else
    die "Claude Code is required, and installing it was declined"
  fi
fi

# 3. The wrapper. Plain `claude-gw` always goes through the pool, whatever the shell.
MODEL_EXPORT=""
if [ -n "$MODEL" ]; then
  MODEL_EXPORT="export ANTHROPIC_MODEL=\"${MODEL}\""
fi
write_wrapper() {
  mkdir -p "$WRAPPER_DIR"
  local body
  body="$(
    cat <<'WRAPPER_BODY'
#!/usr/bin/env bash
# Written by the open-gateway installer. Delete this file (and __PROFILE__) to go back
# to plain Claude Code. Plain `claude` was never touched.
set -euo pipefail

export ANTHROPIC_BASE_URL="__BASE_URL__"
export ANTHROPIC_AUTH_TOKEN="__TOKEN__"
__MODEL_EXPORT__
if [ "${1:-}" = "status" ]; then
  printf 'gateway  %s\n' "${ANTHROPIC_BASE_URL}"
  printf 'token    %s...\n' "$(printf '%s' "${ANTHROPIC_AUTH_TOKEN}" | cut -c1-8)"
  printf 'models   %s\n' "$(curl -sS -H "Authorization: Bearer ${ANTHROPIC_AUTH_TOKEN}" \
    "${ANTHROPIC_BASE_URL}/api/v1/models?provider=anthropic" 2>/dev/null \
    | grep -o '"id"' | wc -l | tr -d ' ' || true)"
  printf 'claude   %s\n' "$(command -v claude || echo 'not installed')"
  exit 0
fi

# --settings wins over ~/.claude/settings.json, which is where an existing Claude Code
# setup keeps its own endpoint: without it the profile below would be ignored.
if [ -f "__PROFILE__" ]; then
  exec claude --settings "__PROFILE__" "$@"
fi
exec claude "$@"
WRAPPER_BODY
  )"
  body="${body//__BASE_URL__/$GATEWAY_URL}"
  body="${body//__TOKEN__/$TOKEN}"
  body="${body//__MODEL_EXPORT__/$MODEL_EXPORT}"
  body="${body//__PROFILE__/$PROFILE}"
  printf '%s\n' "$body" >"$WRAPPER"
  chmod 700 "$WRAPPER"
}

# 4. The profile. Claude Code takes its endpoint from the "env" block of
# ~/.claude/settings.json, and that file wins over exported variables, so the gateway gets
# a file of its own and the wrapper loads it with --settings. Somebody's existing setup
# (another proxy, model aliases) is never rewritten.
#
# The aliases are filled from the catalog the token check just fetched: the account's own
# plan decides which ids exist, and leaving an alias alone would send whatever mapping the
# machine already had.
pick_model() {
  printf '%s' "${CATALOG_JSON}" \
    | tr ',' '\n' \
    | sed -n 's/.*"id": *"\([^"]*\)".*/\1/p' \
    | grep -i -- "$1" 2>/dev/null \
    | head -n 1 \
    || true
}

write_profile() {
  mkdir -p "$CONFIG_DIR"
  local sonnet opus haiku fable
  sonnet="$(pick_model sonnet)"
  opus="$(pick_model opus)"
  haiku="$(pick_model haiku)"
  fable="$(pick_model fable)"
  if command -v python3 >/dev/null 2>&1; then
    if python3 - "$PROFILE" "$GATEWAY_URL" "$TOKEN" "$MODEL" \
      "$sonnet" "$opus" "$haiku" "$fable" <<'PY'
import json
import os
import sys

path, base, token, model, sonnet, opus, haiku, fable = sys.argv[1:9]
env = {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": token}
for name, value in (
    ("ANTHROPIC_MODEL", model),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", sonnet),
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", opus),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", haiku),
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", fable),
):
    if value:
        env[name] = value
temporary = f"{path}.tmp"
with open(temporary, "w", encoding="utf-8") as handle:
    json.dump({"env": env}, handle, indent=2)
    handle.write("\n")
os.replace(temporary, path)
os.chmod(path, 0o600)
PY
    then
      say "wrote ${PROFILE}"
    else
      warn "could not write ${PROFILE}; claude-gw still uses the exported variables"
    fi
  else
    warn "python3 not found, writing a minimal ${PROFILE}"
    printf '{"env": {"ANTHROPIC_BASE_URL": "%s", "ANTHROPIC_AUTH_TOKEN": "%s"%s}}\n' \
      "$GATEWAY_URL" "$TOKEN" "${MODEL:+, \"ANTHROPIC_MODEL\": \"$MODEL\"}" >"$PROFILE"
    chmod 600 "$PROFILE"
  fi
}

# 5. Make the wrapper findable, once, without duplicating a line on the next run.
ensure_path() {
  case ":${PATH}:" in *":${WRAPPER_DIR}:"*) return 0 ;; esac
  local rc=""
  case "${SHELL:-}" in
    *zsh*) rc="${HOME}/.zshrc" ;;
    *bash*) rc="${HOME}/.bashrc" ;;
  esac
  if [ -z "$rc" ]; then
    warn "add ${WRAPPER_DIR} to PATH to use claude-gw (or call it by full path)"
    return 0
  fi
  if grep -qF '# open-gateway' "$rc" 2>/dev/null; then
    return 0
  fi
  printf '\n# open-gateway\nexport PATH="%s:$PATH"\n' "$WRAPPER_DIR" >>"$rc"
  say "added ${WRAPPER_DIR} to PATH in ${rc} (open a new shell to use it)"
}

if [ "$DRY_RUN" = 1 ]; then
  say "would write ${WRAPPER}"
  if [ "$CONFIGURE_CLAUDE" = 1 ]; then
    say "would write ${PROFILE} (gateway settings, ~/.claude/settings.json untouched)"
  fi
  say "nothing was written (--print)"
  exit 0
fi

write_wrapper
say "wrapper ready: ${WRAPPER}"
if [ "$CONFIGURE_CLAUDE" = 1 ]; then
  write_profile
else
  say "only the wrapper was written (--no-configure)"
fi
ensure_path

say ""
say "installed open-gateway ${VERSION}"
say "  gateway  ${GATEWAY_URL}"
say "  start    claude-gw        (gateway profile, plain claude untouched)"
say "  check    claude-gw status"
say "  undo     rm ${WRAPPER} ${PROFILE}"
{% endautoescape %}

