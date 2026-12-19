#!/usr/bin/env bash
# Verify that a release tag is the SemVer tag for versions.env and that its
# commit is on main. It says nothing about image availability; that is checked
# separately before anything is promoted.
#
#   scripts/validate-release-tag.sh <vX.Y.Z[-prerelease]>
set -euo pipefail
cd "$(dirname "$0")/.."

tag="${1:-}"

# shellcheck source=/dev/null
. ./versions.env

if ! printf '%s' "$RELEASE_VERSION" \
      | grep -qE '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'; then
  echo "validate-release-tag: RELEASE_VERSION '$RELEASE_VERSION' is not SemVer without build metadata" >&2
  exit 1
fi

expected="v$RELEASE_VERSION"
if [ "$tag" != "$expected" ]; then
  echo "validate-release-tag: tag '$tag' does not match versions.env release '$expected'" >&2
  exit 1
fi
if ! printf '%s' "$tag" | grep -qE '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'; then
  echo "validate-release-tag: '$tag' is not a supported release tag" >&2
  exit 1
fi

if ! commit="$(git rev-list -n1 "refs/tags/$tag" 2>/dev/null)"; then
  echo "validate-release-tag: tag '$tag' does not exist" >&2
  exit 1
fi
if ! git rev-parse -q --verify refs/remotes/origin/main >/dev/null; then
  echo "validate-release-tag: origin/main is not available; fetch main before releasing" >&2
  exit 1
fi
if ! git merge-base --is-ancestor "$commit" refs/remotes/origin/main; then
  echo "validate-release-tag: tag commit $commit is not on main" >&2
  exit 1
fi

printf 'tag=%s\ncommit=%s\n' "$tag" "$commit"
