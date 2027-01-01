#!/usr/bin/env bash
# Check that the GitHub Release of a tag has the asset RELEASING.md step 3 attaches: install.sh.
# The site's /install.sh redirects to releases/latest/download/install.sh (site/_redirects), so a
# Latest release without it breaks the installer (404). The asset must be the same bytes as
# install.sh in the tag. Read-only: it never uploads or changes the release.
#
# Usage: scripts/check-release-assets.sh vX.Y.Z
# Needs `gh` (authenticated) and the tag in the local git repository.
# Env: TREE_REF (default: the tag) is the git ref the asset is compared with;
#      ATTEMPTS (default 1) / WAIT_SECONDS (default 20) retry while the asset is still missing.
set -euo pipefail

tag="${1:-}"
if [[ -z "$tag" ]]; then
  echo "usage: $0 vX.Y.Z" >&2
  exit 2
fi
tree_ref="${TREE_REF:-$tag}"
attempts="${ATTEMPTS:-1}"
wait_seconds="${WAIT_SECONDS:-20}"
name="install.sh"
path="install.sh"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

id=""
for ((i = 1; i <= attempts; i++)); do
  # one "<id> <name>" line per asset
  gh api "repos/{owner}/{repo}/releases/tags/$tag" --jq '.assets[] | "\(.id) \(.name)"' > "$tmp/assets"
  id="$(awk -v n="$name" '$2 == n {print $1; exit}' "$tmp/assets")"
  if [[ -n "$id" ]]; then
    break
  fi
  if ((i < attempts)); then
    echo "release $tag is missing: $name (attempt $i/$attempts, retrying in ${wait_seconds}s)"
    sleep "$wait_seconds"
  fi
done

if [[ -z "$id" ]]; then
  echo "::error::release $tag is missing asset $name. Attach it from the tag (RELEASING.md step 3): gh release upload $tag $path"
  exit 1
fi

gh api -H "Accept: application/octet-stream" "repos/{owner}/{repo}/releases/assets/$id" > "$tmp/asset"
git show "$tree_ref:$path" > "$tmp/tree"
if cmp -s "$tmp/asset" "$tmp/tree"; then
  echo "ok: $name matches $path in $tree_ref"
else
  echo "::error::release $tag asset $name differs from $path in $tree_ref. Replace it from the tag: gh release upload $tag $path --clobber"
  exit 1
fi
