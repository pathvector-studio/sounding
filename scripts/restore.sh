#!/usr/bin/env bash
# Restore a Sounding snapshot made by scripts/backup.sh.
#
#   scripts/restore.sh --check <snapshot>              # restore into a throwaway database and compare the row
#                                                      # counts with MANIFEST; live data untouched
#   scripts/restore.sh --yes   <snapshot>              # REPLACE the live database with the snapshot
#   scripts/restore.sh --yes --no-start <snapshot>     # same, but leave worker and web stopped (rolling back to an
#                                                      # older version: then run install.sh with SOUNDING_REF=<old tag>)
#
# Both modes first compare db.dump with the sha256 in MANIFEST (a damaged or incomplete snapshot is refused), restore
# the snapshot into a throwaway database, compare the row counts with MANIFEST and check that
# this version knows the snapshot's migration revision (a snapshot taken by a newer Sounding is refused). Only then
# does --yes touch live data: it takes a backup of the current state (scripts/backup.sh), stops sounding-web and
# sounding-worker, drops and recreates the database, restores the dump (including the SELECT grants for the
# read-only role sounding_web, which lives in the cluster and survives), verifies the row counts, and starts worker
# and web from the current image, waiting until they are healthy. The worker re-runs the migrations on start
# (forward only). config/profile.yaml and .env are NOT touched; the snapshot's profile.yaml is there for you to copy
# back by hand if you need it.
set -euo pipefail

die() { printf ' ✗ %s\n' "$*" >&2; exit 1; }
ok()  { printf ' ✓ %s\n' "$*"; }

usage="usage: $0 --check|--yes [--no-start] <snapshot-dir>"
mode=""
snap=""
no_start=0
for arg in "$@"; do
  case "$arg" in
    --check|--yes) [ -z "$mode" ] || die "$usage"; mode="$arg" ;;
    --no-start) no_start=1 ;;
    -*) die "$usage" ;;
    *) [ -z "$snap" ] || die "$usage"; snap="${arg%/}" ;;
  esac
done
{ [ -n "$mode" ] && [ -n "$snap" ]; } || die "$usage"
[ "$no_start" = 0 ] || [ "$mode" = --yes ] || die "--no-start is only for --yes"

cd "$(dirname "$0")/.."
{ [ -f "$snap/db.dump" ] && [ -f "$snap/MANIFEST" ]; } || die "$snap is not a backup snapshot."

# A damaged snapshot (a copy cut short, a bad disk) is refused before anything else, without Docker. Snapshots
# taken before the checksum was recorded (v0.2.0 and older) go on to the throwaway restore, which catches most damage.
sha256_of() { if command -v sha256sum >/dev/null 2>&1; then sha256sum < "$1"; else shasum -a 256 < "$1"; fi | cut -d' ' -f1; }
want_sha="$(sed -n 's/^dump_sha256=//p' "$snap/MANIFEST")"
if [ -n "$want_sha" ]; then
  [ "$(sha256_of "$snap/db.dump")" = "$want_sha" ] \
    || die "db.dump does not match the checksum in MANIFEST: the snapshot is damaged or incomplete. Use another snapshot. Live data was not touched."
  ok "db.dump matches the checksum in MANIFEST"
else
  printf ' - MANIFEST has no checksum (taken by an older backup.sh); the throwaway restore checks the dump\n'
fi

docker compose ps --status running --services 2>/dev/null | grep -qx sounding-db \
  || die "sounding-db is not running (docker compose up -d sounding-db first)."

db() { docker compose exec -T sounding-db sh -c "$1"; }
COUNTS_SQL="select 'sources', count(*) from sources union all
            select 'items', count(*) from items union all
            select 'conversations', count(*) from conversations union all
            select 'conversation_states', count(*) from conversation_states union all
            select 'events', count(*) from events union all
            select 'digests', count(*) from digests union all
            select 'deliveries', count(*) from deliveries union all
            select 'llm_calls', count(*) from llm_calls"
want="$(grep -E '^(sources|items|conversations|conversation_states|events|digests|deliveries|llm_calls)=' "$snap/MANIFEST")"

# compare_counts <database>: die unless the row counts equal MANIFEST.
# The unquoted echo is deliberate: it puts the multi-line counts on one line for the message.
# shellcheck disable=SC2086,SC2116
compare_counts() {
  local got
  got="$(db "psql -U \"\$POSTGRES_USER\" -d $1 -At -F= -c \"$COUNTS_SQL\"" | tr -d '\r')"
  [ "$got" = "$want" ] || die "row counts differ from MANIFEST:
  restored: $(echo $got)
  manifest: $(echo $want)"
  ok "row counts match MANIFEST ($(echo $got))"
}

# The migration revisions the current image knows (the worker runs `alembic upgrade head` on start; a revision it
# does not know stops it from starting at all).
REVISIONS_PY='from alembic.script import ScriptDirectory
from sounding.cli import alembic_config
print(*(r.revision for r in ScriptDirectory.from_config(alembic_config()).walk_revisions()))'

# verify_snapshot: restore into a throwaway database, compare the counts, check the revision. Live data untouched.
check_db="sounding_restore_check"
drop_check_db() { db "dropdb -U \"\$POSTGRES_USER\" --if-exists $check_db" >/dev/null 2>&1 || true; }
verify_snapshot() {
  db "dropdb -U \"\$POSTGRES_USER\" --if-exists $check_db && createdb -U \"\$POSTGRES_USER\" $check_db"
  trap drop_check_db EXIT
  db "pg_restore -U \"\$POSTGRES_USER\" -d $check_db --no-owner --exit-on-error" < "$snap/db.dump" \
    || die "db.dump could not be restored into a throwaway database (see the pg_restore error above): the snapshot is damaged or incomplete. Use another snapshot. Live data was not touched."
  ok "db.dump restored into $check_db"
  compare_counts "$check_db"

  local rev known version
  rev="$(db "psql -U \"\$POSTGRES_USER\" -d $check_db -At -c 'select version_num from alembic_version'" | tr -d '\r')"
  [ -n "$rev" ] || die "the snapshot has no migration revision (alembic_version is empty)."
  known="$(docker compose run --rm --no-deps -T sounding-worker python -c "$REVISIONS_PY" 2>/dev/null | tr -d '\r')" \
    || die "could not read the migration revisions of the current image (docker compose run sounding-worker)."
  version="$(cat VERSION 2>/dev/null || echo unknown)"
  case " $known " in
    *" $rev "*) ok "migration revision $rev is known to this version ($version)" ;;
    *) die "the snapshot is at migration revision $rev, which this version ($version) does not know: it was taken by a newer Sounding (MANIFEST: $(sed -n 's/^version=//p' "$snap/MANIFEST" | grep . || echo 'version not recorded')). Install that version first (SOUNDING_REF=<tag> install.sh), then restore. Live data was not touched." ;;
  esac
  drop_check_db
  trap - EXIT
}

verify_snapshot
if [ "$mode" = "--check" ]; then
  ok "snapshot $snap is restorable"
  exit 0
fi

# --yes: replace live data. The snapshot is known to be good from here on.
scripts/backup.sh
ok "current state saved before restoring (see above)"

on_failure() {
  if [ "$no_start" = 1 ]; then
    printf ' ✗ restore failed; worker and web are left stopped. The state before restoring is in the snapshot above.\n' >&2
  else
    docker compose start sounding-worker sounding-web >/dev/null || true
  fi
}
docker compose stop sounding-web sounding-worker >/dev/null
trap on_failure EXIT
ok "web and worker stopped"

# Drop and recreate rather than --clean: nothing from the live schema (tables added after the
# backup, for example) can be left behind. The dump carries the GRANTs to sounding_web.
# The single quotes are deliberate here and below: $POSTGRES_USER / $POSTGRES_DB expand in the db container.
# shellcheck disable=SC2016
db 'dropdb -U "$POSTGRES_USER" --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
# shellcheck disable=SC2016
db 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' < "$snap/db.dump"
ok "database restored"
# shellcheck disable=SC2016
compare_counts '"$POSTGRES_DB"'
trap - EXIT

if [ "$no_start" = 1 ]; then
  ok "restored $snap; worker and web left stopped (--no-start)"
  printf '   Start them with the version you want, e.g.: SOUNDING_REF=<tag> ./install.sh (or docker compose up -d --wait)\n'
  exit 0
fi

# up, not start: containers made from an older image (after switching versions) are recreated from the current one.
docker compose up -d --no-build --no-deps --wait --wait-timeout 300 sounding-worker sounding-web >/dev/null \
  || die "restored $snap, but worker or web did not become healthy. See: docker compose ps && docker compose logs --tail 50 sounding-worker"
ok "worker and web healthy; restored $snap"
