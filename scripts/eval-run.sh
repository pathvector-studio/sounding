#!/usr/bin/env bash
# Run the evaluation set (specs/eval-set.md, stage B) against a throwaway PostgreSQL, then remove it.
#
#   scripts/eval-run.sh --fake good                 # keyless rehearsal: nothing is sent, record in the temp dir
#   scripts/eval-run.sh --fake false-agreement      # keyless rehearsal of a regression
#   scripts/eval-run.sh --env-file ~/.config/sounding/eval.env --budget-usd 2   # REAL model: sends and costs money
#
# --env-file is read inside this script's process only (never printed). Every other argument goes to
# `python -m sounding.evalset run` (--case, --budget-usd, --pause-seconds, --out, --allow-high-budget).
# Steps and guards: docs/eval-run.md.
set -euo pipefail

cd "$(dirname "$0")/../backend"

env_file=""
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) env_file="${2:?--env-file needs a path}"; shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done

fake=0
for a in "${args[@]+"${args[@]}"}"; do [ "$a" = "--fake" ] && fake=1; done

if [ "$fake" -eq 0 ]; then
  if [ -n "$env_file" ]; then
    [ -r "$env_file" ] || { echo "error: cannot read $env_file" >&2; exit 2; }
    set -a; . "$env_file"; set +a
  fi
  if [ -z "${LLM_PROVIDER:-}" ] || [ "${LLM_PROVIDER}" = "none" ]; then
    echo "LLM_PROVIDER is none or unset: nothing to send. Use --fake good for a keyless rehearsal," >&2
    echo "or --env-file <file with LLM_PROVIDER / LLM_API_KEY> for a real run (docs/eval-run.md)." >&2
    exit 2
  fi
  echo "REAL RUN: the synthetic cases go to provider '${LLM_PROVIDER}' and this costs money." >&2
else
  unset LLM_PROVIDER LLM_API_KEY LLM_API_BASE  # a rehearsal never needs them
fi

uv run python -m sounding.evalset check

name="sounding-eval-$(date +%s)-$$"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --rm --name "$name" -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=sounding_eval \
  -p "127.0.0.1:${port}:5432" postgres:16 >/dev/null
for _ in $(seq 1 60); do
  if docker exec "$name" pg_isready -U postgres -d sounding_eval >/dev/null 2>&1; then break; fi
  sleep 1
done

status=0
EVAL_DATABASE_URL="postgresql+psycopg://postgres:postgres@127.0.0.1:${port}/sounding_eval" \
  uv run python -m sounding.evalset run "${args[@]+"${args[@]}"}" || status=$?
exit "$status"
