#!/usr/bin/env bash
# Backup / restore and upgrade drills on a throwaway instance (synthetic data, local only).
#
#   scripts/drill-restore-upgrade.sh restore [--ref <branch-or-tag>] [--keep]
#   scripts/drill-restore-upgrade.sh upgrade [--from <tag>] [--ref <branch-or-tag>] [--keep]
#   scripts/drill-restore-upgrade.sh rollback [--from <tag>] [--ref <branch-or-tag>] [--keep]
#   scripts/drill-restore-upgrade.sh failed-upgrade [--from <tag>] [--ref <branch-or-tag>] [--keep]
#
#   restore  install <ref> -> synthetic feed -> digest (webhook once) -> scripts/backup.sh -> a snapshot that claims a
#            newer migration revision, and one whose db.dump is cut short (with and without the checksum in
#            MANIFEST), are refused by restore.sh --yes with live data untouched -> destroy the instance
#            (containers, volume, image, directory) -> install <ref> again into an empty directory -> put .env and
#            the snapshot's profile.yaml back -> scripts/restore.sh --yes -> the data, profile and .env are the same.
#   upgrade  install <from> (default: the newest vX.Y.Z tag) -> same data -> scripts/backup.sh -> install.sh again with
#            <ref> (the documented update path) -> migrations at head, data, profile and .env the same.
#   rollback upgrade as above, then back to <from> (README 「更新」): restore.sh --yes --no-start <pre-upgrade snapshot>
#            -> install.sh with <from> -> version, migration revision, data, profile and .env as before the upgrade.
#   failed-upgrade
#            install <from> -> same data -> backup -> install.sh with a throwaway commit on top of <ref> whose new
#            migrations change data and then fail -> install.sh stops, the worker logs the migration error, the database
#            is exactly as before (revision, rows) -> install.sh with <from>, no restore -> everything as before.
#   --ref    the version under test (default: the current branch). Only committed changes are tested.
#   --keep   leave the instance and the work directory in place (the script prints how to remove them).
#
# Seeding reuses scripts/smoke-fresh-install-driver.py, so nothing leaves the machine: LLM_PROVIDER=none, FETCH_CONTACT
# empty, the feed and the webhook receiver listen on 127.0.0.1 inside a one-off worker container. Building the image
# pulls the base images and Python packages, as a normal install does. See docs/restore-upgrade-drill.md.
set -euo pipefail

mode="${1:-}"
case "$mode" in restore|upgrade|rollback|failed-upgrade) shift ;; -h|--help|"") sed -n '2,27p' "$0"; exit 0 ;; *) echo "unknown mode: $mode" >&2; exit 2 ;; esac
ref=""
from=""
keep=0
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) ref="${2:?--ref needs a value}"; shift 2 ;;
    --from) from="${2:?--from needs a value}"; shift 2 ;;
    --keep) keep=1; shift ;;
    -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ "$mode" != restore ] || [ -z "$from" ] || { echo "--from is only for upgrade and rollback" >&2; exit 2; }

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$here" rev-parse --show-toplevel)"
if [ -z "$ref" ]; then
  ref="$(git -C "$repo" symbolic-ref --short -q HEAD)" || { echo "detached HEAD: pass --ref <branch-or-tag>" >&2; exit 2; }
fi
if [ "$mode" != restore ] && [ -z "$from" ]; then
  from="$(git -C "$repo" tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)"
  [ -n "$from" ] || { echo "no vX.Y.Z tag to upgrade from: pass --from" >&2; exit 2; }
fi
if [ -n "$(git -C "$repo" status --porcelain --untracked-files=no)" ]; then
  echo "note: uncommitted changes are not part of the drill (install.sh clones ${ref})" >&2
fi

work="$(mktemp -d "${TMPDIR:-/tmp}/sounding-drill.XXXXXX")"
dir="${work}/sounding"
backups="${work}/backups"
vault="${work}/vault"          # stands for "somewhere safe" where the operator keeps .env (backup.sh does not copy it)
instance="sounding-drill-$(date +%s)"
token="$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
inner_port=18765
started=0

step() { printf '\n==> %s\n' "$*"; }
fail() { printf ' ✗ %s\n' "$*" >&2; exit 1; }
ok()   { printf ' ✓ %s\n' "$*"; }
compose() { (cd "$dir" && docker compose "$@"); }

destroy() {  # containers, the database volume and the image of this instance (never another one)
  if [ -f "${dir}/docker-compose.yml" ]; then compose down -v --remove-orphans >/dev/null 2>&1 || true; fi
  docker image rm "${instance}-app:local" >/dev/null 2>&1 || true
}
cleanup() {
  local rc=$?
  if [ "$keep" = 1 ]; then
    printf '\nKept: %s (instance %s, port %s). Remove with:\n' "$work" "$instance" "$port"
    printf '  (cd %s && docker compose down -v) && docker image rm %s-app:local && rm -r %s\n' "$dir" "$instance" "$work"
    return
  fi
  if [ "$started" = 1 ] && [ "$rc" != 0 ] && [ -f "${dir}/docker-compose.yml" ]; then
    (compose ps -a && compose logs --tail 40) >&2 || true
  fi
  destroy
  rm -rf "$work"
  exit "$rc"
}
trap cleanup EXIT

set_env() {  # KEY VALUE into .env without printing the value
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

write_profile() {  # $1: digest schedule, $2: feeds block
  cat > "${dir}/config/profile.yaml" <<EOF
# Written by scripts/drill-restore-upgrade.sh: synthetic, local only.
profile:
  language: en
  digest:
    schedule: "$1"
    max_threads: 10
    max_items: 15
ietf:
  working_groups: []
  drafts: []
  extra_lists: []
$2
keywords:
  include: [smoketest]
  exclude: []
people: []
EOF
}

src="$repo"   # where install.sh fetches from (failed-upgrade: a throwaway clone with one extra commit)
install() {  # <ref> [VAR=value ...]
  local r="$1"; shift
  SOUNDING_DIR="$dir" SOUNDING_REPO="file://${src}" SOUNDING_REF="$r" SOUNDING_INSTANCE="$instance" \
    SOUNDING_PORT="$port" SOUNDING_NONINTERACTIVE=1 SOUNDING_FETCH_CONTACT="" SOUNDING_LLM_PROVIDER=none \
    env "$@" bash "${repo}/install.sh"
}

# Before anything is built or started: this checkout must use only this instance's names. Versions before the
# per-instance image (v0.1.0) tag a shared sounding-app:local; an override pins this instance's own tag so the drill
# never retags the image of a Sounding already running on this machine.
guard_names() {
  if ! grep -q 'SOUNDING_INSTANCE:-sounding}-app:local' "${dir}/docker-compose.yml"; then
    printf 'services:\n  sounding-worker:\n    image: %s-app:local\n  sounding-web:\n    image: %s-app:local\n' \
      "$instance" "$instance" > "${dir}/docker-compose.override.yml"
    ok "this version tags a shared image name: docker-compose.override.yml pins ${instance}-app:local"
  fi
  local name images
  name="$(compose config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])')"
  [ "$name" = "$instance" ] || fail "compose project is '${name}', not '${instance}'"
  images="$(compose config --images)"
  if printf '%s\n' "$images" | grep -E -- '-app:local$' | grep -vqx "${instance}-app:local"; then
    fail "an app image outside this instance would be built: ${images}"
  fi
  ok "compose project ${name}; app image ${instance}-app:local only"
}

psql_q() { compose exec -T sounding-db sh -c "psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -At -F= -c \"$1\"" | tr -d '\r'; }

# A fingerprint of what must survive: row counts, an md5 of every row of the user-visible tables, the newest
# digest id, the profile and .env checksums (values never printed). The alembic revision is kept apart (an upgrade
# may move it forward).
TABLES="sources items conversations conversation_states events digests deliveries llm_calls"
fingerprint() {
  local t q=""
  for t in $TABLES; do
    q="${q}select '${t}', count(*) || ':' || coalesce(md5(string_agg(row_to_json(x)::text, '|' order by row_to_json(x)::text)), '-') from ${t} x union all "
  done
  q="${q}select 'latest_digest', coalesce(max(id)::text, '-') from digests"
  psql_q "$q"
  printf 'profile.yaml=%s\n' "$(shasum -a 256 < "${dir}/config/profile.yaml" | cut -d' ' -f1)"
  printf '.env=%s\n' "$(shasum -a 256 < "${dir}/.env" | cut -d' ' -f1)"
}
alembic_rev() { psql_q "select version_num from alembic_version"; }
show_fp() {
  sed -E 's/=([0-9]+):([0-9a-f]{8})[0-9a-f]*$/=\1 rows (md5 \2…)/; s/=0:-$/=0 rows/;
          s/^profile\.yaml=(.{12}).*/profile.yaml=sha256 \1…/; s/^\.env=.*/.env=sha256 compared (not shown)/' <<< "$1" \
    | sed 's/^/    /'
}

compare() {  # <before> <after> <label>
  if [ "$1" = "$2" ]; then ok "$3: every row, profile.yaml and .env identical"; show_fp "$2"; return; fi
  echo "before:" >&2; show_fp "$1" >&2; echo "after:" >&2; show_fp "$2" >&2
  fail "$3: the fingerprint differs"
}

seed() {  # <ref>: install, start, fetch the synthetic feed, build a digest, then make the instance quiet
  step "install.sh ${1}, prepare only (instance ${instance}, port ${port})"
  install "$1" SOUNDING_NO_START=1
  guard_names
  # No webhook yet: the resident worker may build a digest at a minute boundary before it is stopped below; with the
  # webhook on, that digest's failed delivery (no receiver yet) would be retried by the driver and the receiver get 2.
  write_profile "* * * * *" "feeds: []"
  set_env DELIVERY_CHANNELS "web,atom"

  step "install.sh ${1} again: build and start"
  started=1
  install "$1"
  [ "$(curl -fsS "http://127.0.0.1:${port}/healthz")" = ok ] || fail "healthz is not ok"
  ok "healthy: GET /healthz -> ok ($(cat "${dir}/VERSION"))"

  step "seed: synthetic feed -> digest -> webhook once (one-off worker container)"
  compose stop sounding-worker >/dev/null
  # The one-off container below reads .env when it starts, so only it sends to the webhook.
  set_env DELIVERY_CHANNELS "web,atom,webhook"
  set_env WEBHOOK_URL "http://127.0.0.1:${inner_port}/hook/drill-${token}"
  write_profile "* * * * *" "feeds:
  - url: http://127.0.0.1:${inner_port}/feed.xml
    weight: 1.0"
  local out
  out="$(compose run --rm --no-deps -T sounding-worker python - "$inner_port" "$token" \
           < "${here}/smoke-fresh-install-driver.py")" || { echo "$out"; fail "seeding failed"; }
  echo "$out"
  digest_id="$(printf '%s\n' "$out" | sed -n 's/^SMOKE-RESULT //p' | python3 -c 'import json, sys; print(json.load(sys.stdin)["digest_id"])')"

  # Quiet from here on: no feeds and a digest schedule that does not fire during the drill, so a started worker
  # writes nothing to the counted tables and before/after can be compared row by row.
  write_profile "0 0 1 1 *" "feeds: []"
  ok "digest ${digest_id} built; profile switched to no feeds and a yearly schedule"
}

check_served() {  # the web UI (read-only role) serves the seeded digest and the webhook is not sent again
  curl -fsS "http://127.0.0.1:${port}/api/digests/${digest_id}" | grep -q "Sounding smoketest ${token}" \
    || fail "GET /api/digests/${digest_id} does not contain the synthetic item"
  ok "GET /api/digests/${digest_id} serves the synthetic item"
  local out
  out="$(compose run --rm --no-deps -T sounding-worker python -m sounding deliver --digest "$digest_id" --channel webhook 2>&1)" || true
  printf '%s\n' "$out" | grep -q already_sent || { echo "$out" >&2; fail "deliver did not report already_sent"; }
  ok "deliver --digest ${digest_id} --channel webhook -> already_sent (no second send)"
}

backup() {
  step "backup: scripts/backup.sh, then scripts/restore.sh --check"
  (cd "$dir" && BACKUP_DIR="$backups" scripts/backup.sh)
  # Snapshot names are UTC timestamps (no spaces), so a plain ls is safe here (as in backup.sh).
  # shellcheck disable=SC2012
  snap="$(ls -1d "$backups"/2*Z | tail -n 1)"
  (cd "$dir" && scripts/restore.sh --check "$snap")
}

wait_up() { compose up -d --no-build --wait --wait-timeout 300 >/dev/null; ok "all services healthy"; }

# A snapshot taken by a "newer Sounding" (its migration revision unknown to this version) must be refused before
# restore.sh touches the live database. Made by moving alembic_version forward for one backup, then back.
refuse_newer() {  # <expected fingerprint>
  step "a snapshot from a newer version: scripts/restore.sh --yes refuses it, live data untouched"
  local future="zzzz_drill_future" fsnap out
  psql_q "update alembic_version set version_num = '${future}'" >/dev/null
  sleep 1   # backup.sh names snapshots by the second
  (cd "$dir" && BACKUP_DIR="${work}/future" scripts/backup.sh) >/dev/null
  psql_q "update alembic_version set version_num = '${rev_before}'" >/dev/null
  # shellcheck disable=SC2012
  fsnap="$(ls -1d "${work}/future"/2*Z | tail -n 1)"
  if out="$(cd "$dir" && BACKUP_DIR="$backups" scripts/restore.sh --yes "$fsnap" 2>&1)"; then
    echo "$out" >&2; fail "restore.sh --yes accepted a snapshot at an unknown migration revision"
  fi
  printf '%s\n' "$out" | grep -q "does not know" || { echo "$out" >&2; fail "restore.sh failed for another reason"; }
  ok "refused: $(printf '%s\n' "$out" | grep -o 'migration revision [^ ]*, which this version ([^)]*) does not know')"
  compare "$1" "$(fingerprint)" "after the refused restore"
  [ "$(compose ps --status running --services | grep -c '^sounding-\(worker\|web\)$')" = 2 ] \
    || fail "worker and web are not running after the refused restore"
  ok "worker and web kept running"
}

# A damaged snapshot (db.dump cut in half, as an interrupted copy leaves it) must be refused before restore.sh touches
# the live database: by the checksum in MANIFEST, and, for a snapshot without one (older backup.sh), by the throwaway
# restore. Neither may take the pre-restore backup, leave the throwaway database behind or stop worker and web.
refuse_damaged() {  # <expected fingerprint>
  step "a damaged snapshot (db.dump cut short): scripts/restore.sh --yes refuses it, live data untouched"
  local d="${work}/damaged" size out n_before case_ expect
  n_before="$(find "$backups" -mindepth 1 -maxdepth 1 -name '2*Z' | wc -l | tr -d ' ')"
  size="$(wc -c < "${snap}/db.dump" | tr -d ' ')"
  for case_ in checksum no-checksum; do
    rm -rf "$d"; mkdir -p "$d"
    head -c "$((size / 2))" "${snap}/db.dump" > "${d}/db.dump"
    if [ "$case_" = checksum ]; then
      cp "${snap}/MANIFEST" "${d}/MANIFEST"
      grep -q '^dump_sha256=' "${d}/MANIFEST" || fail "backup.sh did not record dump_sha256 in MANIFEST"
      expect="does not match the checksum in MANIFEST"
    else
      grep -v '^dump_sha256=' "${snap}/MANIFEST" > "${d}/MANIFEST"
      expect="could not be restored into a throwaway database"
    fi
    if out="$(cd "$dir" && BACKUP_DIR="$backups" scripts/restore.sh --yes "$d" 2>&1)"; then
      echo "$out" >&2; fail "restore.sh --yes accepted a damaged snapshot (${case_})"
    fi
    printf '%s\n' "$out" | grep -q "$expect" || { echo "$out" >&2; fail "restore.sh failed for another reason (${case_})"; }
    ok "refused (${case_}): ${expect}"
  done
  compare "$1" "$(fingerprint)" "after the refused restores"
  [ "$(find "$backups" -mindepth 1 -maxdepth 1 -name '2*Z' | wc -l | tr -d ' ')" = "$n_before" ] \
    || fail "restore.sh took a pre-restore backup although the snapshot was refused"
  [ "$(psql_q "select count(*) from pg_database where datname = 'sounding_restore_check'")" = 0 ] \
    || fail "the throwaway database sounding_restore_check was left behind"
  [ "$(compose ps --status running --services | grep -c '^sounding-\(worker\|web\)$')" = 2 ] \
    || fail "worker and web are not running after the refused restores"
  ok "no pre-restore backup taken, no throwaway database left, worker and web kept running"
}

upgrade_to() {  # <ref>: the update path in README (install.sh again with the new ref)
  step "upgrade: install.sh again with ${1} (the update path in README)"
  rm -f "${dir}/docker-compose.override.yml"   # test the new version's own compose file
  install "$1" SOUNDING_NO_START=1             # checkout only, so the names are checked before anything is built
  guard_names
  install "$1"
  wait_up
}

# A throwaway clone of this repository with one commit on top of <ref>: two new migrations, the first creates a table
# and changes rows that the drill counts, the second fails. An update that skips versions runs several migrations in
# one go like this; all of them must be rolled back together (one transaction, backend/alembic/env.py).
make_broken() {  # <ref>: sets src; install.sh then installs branch drill-broken from it
  local r="$1" versions head
  src="${work}/src"
  git clone -q --no-hardlinks "$repo" "$src"
  git -C "$src" checkout -q -b drill-broken "$(git -C "$repo" rev-parse "${r}^{commit}")"
  versions="${src}/backend/alembic/versions"
  head="$(python3 - "$versions" <<'EOF'
import pathlib, re, sys
revs, downs = set(), set()
for f in pathlib.Path(sys.argv[1]).glob("*.py"):
    s = f.read_text()
    revs |= set(re.findall(r'^revision\s*=\s*"([^"]+)"', s, re.M))
    downs |= set(re.findall(r'^down_revision\s*=\s*"([^"]+)"', s, re.M))
(head,) = revs - downs
print(head)
EOF
)"
  cat > "${versions}/9001_drill_partial.py" <<EOF
"""drill: changes data, then the next migration fails (scripts/drill-restore-upgrade.sh failed-upgrade)"""
from alembic import op

revision = "9001"
down_revision = "${head}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TABLE drill_partial (id int)")
    op.execute("UPDATE sources SET last_status = 'changed by the failed upgrade'")
    op.execute("DELETE FROM deliveries")


def downgrade() -> None:
    pass
EOF
  cat > "${versions}/9002_drill_fail.py" <<'EOF'
"""drill: a migration that fails (scripts/drill-restore-upgrade.sh failed-upgrade)"""
from alembic import op

revision = "9002"
down_revision = "9001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SELECT 1 / 0")


def downgrade() -> None:
    pass
EOF
  git -C "$src" add backend/alembic/versions
  git -C "$src" -c user.name=drill -c user.email=drill@example.com -c core.hooksPath=/dev/null \
    commit -q -m "drill: a migration that fails"
  ok "throwaway commit on ${r} (alembic ${head} -> 9001 changes rows -> 9002 fails), branch drill-broken in ${src}"
}

if [ "$mode" = failed-upgrade ]; then
  seed "$from"
  wait_up
  old_version="$(cat "${dir}/VERSION")"
  before="$(fingerprint)"; rev_before="$(alembic_rev)"
  backup   # README: take a backup before updating (not used below: the failed upgrade must not need it)
  step "a broken new version: ${ref} plus migrations that change data and then fail"
  make_broken "$ref"

  step "upgrade: install.sh with the broken version (the update path in README) must fail"
  rm -f "${dir}/docker-compose.override.yml"
  install drill-broken SOUNDING_NO_START=1
  guard_names
  if out="$(install drill-broken 2>&1)"; then
    printf '%s\n' "$out" | tail -n 20 >&2; fail "install.sh succeeded with a failing migration"
  fi
  grep -q "did not become healthy" <<< "$out" || { printf '%s\n' "$out" | tail -n 30 >&2; fail "install.sh failed for another reason"; }
  ok "install.sh stopped: Some services did not become healthy"
  out="$(compose logs --no-log-prefix sounding-worker 2>&1)"   # not piped into grep -q: SIGPIPE + pipefail
  grep -q "DivisionByZero" <<< "$out" \
    || { printf '%s\n' "$out" | tail -n 40 >&2; fail "the worker log does not show the migration error"; }
  ok "the worker log shows the migration error (docker compose logs sounding-worker)"
  [ "$(alembic_rev)" = "$rev_before" ] || fail "alembic revision ${rev_before} -> $(alembic_rev) after the failed upgrade"
  [ "$(psql_q "select count(*) from information_schema.tables where table_name = 'drill_partial'")" = 0 ] \
    || fail "the table of the first new migration is left behind"
  ok "alembic still ${rev_before}; the first new migration's table is gone"
  compare "$before" "$(fingerprint)" "after the failed upgrade (no restore)"

  step "go back: install.sh with ${from}, without restoring anything (docs/operations.md 5 章 6)"
  install "$from" SOUNDING_NO_START=1
  guard_names
  install "$from"
  wait_up

  step "verify"
  after="$(fingerprint)"; rev_after="$(alembic_rev)"
  [ "$(cat "${dir}/VERSION")" = "$old_version" ] || fail "VERSION is $(cat "${dir}/VERSION"), not ${old_version}"
  [ "$rev_after" = "$rev_before" ] || fail "alembic revision ${rev_before} -> ${rev_after}"
  ok "back at ${from} (${old_version}), alembic ${rev_after}"
  compare "$before" "$after" "back at ${from}"
  check_served
  printf '\nPASS: failed-upgrade drill %s -> %s + failing migration -> %s: the failed upgrade left digest %s, rows, revision, profile.yaml and .env as they were; %s started again without a restore.\n' \
    "$from" "$ref" "$from" "$digest_id" "$from"
elif [ "$mode" = restore ]; then
  seed "$ref"
  wait_up
  before="$(fingerprint)"; rev_before="$(alembic_rev)"
  backup
  refuse_newer "$before"
  refuse_damaged "$before"
  mkdir -m 700 "$vault"; cp -p "${dir}/.env" "${vault}/.env"
  ok ".env kept aside (as the operator keeps it outside the backup)"

  step "destroy the instance: containers, database volume, image, directory"
  destroy
  rm -rf "$dir"
  [ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=${instance}")" ] || fail "a volume of ${instance} is left"
  [ -z "$(docker ps -aq --filter "label=com.docker.compose.project=${instance}")" ] || fail "a container of ${instance} is left"
  ok "nothing of ${instance} is left"

  step "reinstall ${ref} into an empty directory, put .env and the snapshot's profile.yaml back, start"
  install "$ref" SOUNDING_NO_START=1
  guard_names
  cat "${vault}/.env" > "${dir}/.env"
  cp "${snap}/profile.yaml" "${dir}/config/profile.yaml"
  install "$ref"
  [ "$(psql_q 'select count(*) from digests')" = 0 ] || fail "the new database is not empty"
  ok "new instance is up with an empty database (digests: 0)"

  step "restore: scripts/restore.sh --yes"
  (cd "$dir" && BACKUP_DIR="$backups" scripts/restore.sh --yes "$snap")
  wait_up

  step "verify"
  after="$(fingerprint)"; rev_after="$(alembic_rev)"
  compare "$before" "$after" "restored"
  [ "$rev_before" = "$rev_after" ] || fail "alembic revision ${rev_before} -> ${rev_after}"
  ok "alembic revision ${rev_after}"
  check_served
  printf '\nPASS: restore drill (%s): digest %s, rows, profile.yaml and .env survived backup -> destroy -> reinstall -> restore.\n' \
    "$ref" "$digest_id"
elif [ "$mode" = rollback ]; then
  seed "$from"
  wait_up
  old_version="$(cat "${dir}/VERSION")"
  before="$(fingerprint)"; rev_before="$(alembic_rev)"
  backup   # README: take a backup before updating; this is the snapshot rolled back to
  upgrade_to "$ref"
  new_version="$(cat "${dir}/VERSION")"
  ok "now at ${ref} (${new_version}), alembic $(alembic_rev)"

  step "roll back (README 「更新」): restore.sh --yes --no-start <pre-upgrade snapshot>, then install.sh ${from}"
  (cd "$dir" && BACKUP_DIR="$backups" scripts/restore.sh --yes --no-start "$snap")
  [ -z "$(compose ps --status running --services | grep '^sounding-\(worker\|web\)$' || true)" ] \
    || fail "worker or web is running after restore.sh --no-start"
  ok "worker and web stayed stopped, so the ${ref} worker did not migrate the restored database"
  install "$from" SOUNDING_NO_START=1
  guard_names
  install "$from"
  wait_up

  step "verify"
  after="$(fingerprint)"; rev_after="$(alembic_rev)"
  [ "$(cat "${dir}/VERSION")" = "$old_version" ] || fail "VERSION is $(cat "${dir}/VERSION"), not ${old_version}"
  [ "$rev_after" = "$rev_before" ] || fail "alembic revision ${rev_before} -> ${rev_after}"
  ok "back at ${from} (${old_version}), alembic ${rev_after}"
  compare "$before" "$after" "rolled back"
  check_served
  printf '\nPASS: rollback drill %s -> %s -> %s: version, migration revision, digest %s, rows, profile.yaml and .env as before the upgrade.\n' \
    "$from" "$ref" "$from" "$digest_id"
else
  seed "$from"
  wait_up
  old_version="$(cat "${dir}/VERSION")"
  before="$(fingerprint)"; rev_before="$(alembic_rev)"
  backup   # README: take a backup before updating
  upgrade_to "$ref"
  new_version="$(cat "${dir}/VERSION")"
  ok "checkout ${from} (${old_version}) -> ${ref} (${new_version})"

  step "verify"
  after="$(fingerprint)"; rev_after="$(alembic_rev)"
  head="$(compose run --rm --no-deps -T sounding-worker python -c \
    'from alembic.script import ScriptDirectory; from sounding.cli import alembic_config; print(ScriptDirectory.from_config(alembic_config()).get_current_head())' | tr -d '\r')"
  [ "$rev_after" = "$head" ] || fail "database at ${rev_after}, the new version's head is ${head}"
  ok "alembic ${rev_before} -> ${rev_after} (head of ${ref})"
  compare "$before" "$after" "upgraded"
  check_served
  printf '\nPASS: upgrade drill %s (%s) -> %s (%s): migrations at head; digest %s, rows, profile.yaml and .env kept.\n' \
    "$from" "$old_version" "$ref" "$new_version" "$digest_id"
fi
