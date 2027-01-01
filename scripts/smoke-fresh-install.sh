#!/usr/bin/env bash
# Fresh-install smoke test: install.sh into a throwaway directory as its own instance, start it, check health, fetch a
# synthetic RSS feed, build a digest, see the webhook land exactly once, and see reruns send nothing. Then remove it.
#
#   scripts/smoke-fresh-install.sh [--ref <branch-or-tag>] [--keep]
#
#   --ref   what install.sh checks out (default: the current branch). Only committed changes are tested.
#   --keep  leave the instance, its image and the directory in place (the script prints how to remove them).
#
# Nothing is contacted outside this machine by Sounding itself: LLM_PROVIDER=none, FETCH_CONTACT empty (no IETF), and the
# feed and the webhook receiver listen on 127.0.0.1 inside a one-off worker container. Building the image pulls the base
# images and Python packages, as a normal install does. See docs/fresh-install-smoke.md.
set -euo pipefail

ref=""
keep=0
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) ref="${2:?--ref needs a value}"; shift 2 ;;
    --keep) keep=1; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$here" rev-parse --show-toplevel)"
if [ -z "$ref" ]; then
  ref="$(git -C "$repo" symbolic-ref --short -q HEAD)" || { echo "detached HEAD: pass --ref <branch-or-tag>" >&2; exit 2; }
fi
if [ -n "$(git -C "$repo" status --porcelain --untracked-files=no)" ]; then
  echo "note: uncommitted changes are not part of the test (install.sh clones ${ref})" >&2
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/sounding-smoke.XXXXXX")"
dir="${work}/sounding"
stamp="$(date +%s)"
instance="sounding-smoke-${stamp}"
token="$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
inner_port=18765   # inside the one-off worker container's own network namespace
started=0

step() { printf '\n==> %s\n' "$*"; }
cleanup() {
  local rc=$?
  if [ "$keep" = 1 ]; then
    printf '\nKept: %s (instance %s, port %s). Remove with:\n' "$dir" "$instance" "$port"
    printf '  (cd %s && docker compose down -v) && docker image rm %s-app:local && rm -r %s\n' "$dir" "$instance" "$work"
    return
  fi
  if [ "$started" = 1 ] && [ "$rc" != 0 ]; then
    (cd "$dir" && docker compose ps -a && docker compose logs --tail 40) >&2 || true
  fi
  if [ -f "${dir}/docker-compose.yml" ]; then
    (cd "$dir" && docker compose down -v --remove-orphans >/dev/null 2>&1) || true
  fi
  docker image rm "${instance}-app:local" >/dev/null 2>&1 || true
  rm -rf "$work"
  exit "$rc"
}
trap cleanup EXIT

# Replace KEY=... in .env (or append it), like install.sh, without printing any value.
set_env() {
  local key="$1" value="$2" tmp line found=0
  tmp="$(mktemp "${dir}/.env.XXXXXX")"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "${key}="*) printf '%s=%s\n' "$key" "$value"; found=1 ;;
      *) printf '%s\n' "$line" ;;
    esac
  done < "${dir}/.env" > "$tmp"
  if [ "$found" = 0 ]; then printf '%s=%s\n' "$key" "$value" >> "$tmp"; fi
  cat "$tmp" > "${dir}/.env"
  rm -f "$tmp"
}
get_env() { grep -E "^$1=" "${dir}/.env" | tail -n 1 | cut -d= -f2- | tr -d '"' || true; }

write_profile() {  # $1: feeds block
  cat > "${dir}/config/profile.yaml" <<EOF
# Written by scripts/smoke-fresh-install.sh: synthetic, local only.
profile:
  language: en
  digest:
    schedule: "* * * * *"
    max_threads: 10
    max_items: 15
ietf:
  working_groups: []
  drafts: []
  extra_lists: []
$1
keywords:
  include: [smoketest]
  exclude: []
people: []
EOF
}

install() {
  SOUNDING_DIR="$dir" SOUNDING_REPO="file://${repo}" SOUNDING_REF="$ref" SOUNDING_INSTANCE="$instance" \
    SOUNDING_PORT="$port" SOUNDING_NONINTERACTIVE=1 SOUNDING_FETCH_CONTACT="" SOUNDING_LLM_PROVIDER=none \
    "$@" bash "${repo}/install.sh"
}

step "1/6 install.sh, prepare only (ref ${ref}, instance ${instance}, port ${port})"
install env SOUNDING_NO_START=1
[ "$(get_env LLM_PROVIDER)" = none ] || { echo "LLM_PROVIDER is not none" >&2; exit 1; }
[ -z "$(get_env FETCH_CONTACT)" ] || { echo "FETCH_CONTACT is not empty" >&2; exit 1; }
[ "$(get_env COMPOSE_PROJECT_NAME)" = "$instance" ] || { echo "COMPOSE_PROJECT_NAME was not set" >&2; exit 1; }

# Before the first start: no feeds (the worker fetches at startup and nothing may leave the machine) and no webhook.
# The resident worker may build a digest at a minute boundary before it is stopped below; with the webhook on, that
# digest's failed delivery (no receiver yet) would be retried by the driver's first digest and the receiver would get 2.
write_profile "feeds: []"
set_env DELIVERY_CHANNELS "web,atom"

step "2/6 install.sh again: build and start (waits until healthy)"
started=1
install env
(cd "$dir" && docker compose ps --format '{{.Service}} {{.Status}}')

step "3/6 health"
health="$(curl -fsS "http://127.0.0.1:${port}/healthz")"
[ "$health" = ok ] || { echo "healthz returned: ${health}" >&2; exit 1; }
echo "GET /healthz -> ${health}"

# The running worker would fetch and send on its own schedule; stop it so the steps below are the only senders.
(cd "$dir" && docker compose stop sounding-worker >/dev/null)
# The one-off container below reads .env when it starts, so only it sends to the webhook.
set_env DELIVERY_CHANNELS "web,atom,webhook"
set_env WEBHOOK_URL "http://127.0.0.1:${inner_port}/hook/smoke-${token}"
write_profile "feeds:
  - url: http://127.0.0.1:${inner_port}/feed.xml
    weight: 1.0"

step "4/6 fetch -> digest -> webhook once -> reruns send nothing (one-off worker container)"
out="$(cd "$dir" && docker compose run --rm --no-deps -T sounding-worker \
         python - "$inner_port" "$token" < "${here}/smoke-fresh-install-driver.py")" || { echo "$out"; exit 1; }
echo "$out"
result="$(printf '%s\n' "$out" | sed -n 's/^SMOKE-RESULT //p')"
[ -n "$result" ] || exit 1
digest_id="$(printf '%s' "$result" | python3 -c 'import json, sys; print(json.load(sys.stdin)["digest_id"])')"

step "5/6 the web UI serves the digest"
curl -fsS "http://127.0.0.1:${port}/api/digests/${digest_id}" | grep -q "Sounding smoketest ${token}" \
  || { echo "GET /api/digests/${digest_id} does not contain the synthetic item" >&2; exit 1; }
echo "GET /api/digests/${digest_id} -> contains the synthetic item"

step "6/6 status"
(cd "$dir" && docker compose run --rm --no-deps -T sounding-worker python -m sounding status) | grep -E "^delivery webhook" || true

printf '\nPASS: fresh install (%s) -> healthy -> fetched -> digest %s -> webhook delivered once, reruns sent nothing.\n' \
  "$ref" "$digest_id"
