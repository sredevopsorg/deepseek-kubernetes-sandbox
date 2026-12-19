#!/usr/bin/env bash
# Verify that a release tag is the SemVer tag for versions.env, that its commit
# is on main and that the commit introduced RELEASE_VERSION (the release-prep
# commit whose image was built). It says nothing about image availability; that
# is checked separately before anything is promoted.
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

# The image build workflows path-filter on build inputs (including versions.env),
# so only the release-prep commit that introduces RELEASE_VERSION has a
# sha-<commit> image to promote. Reject a tag on a later commit such as a
# changelog-only follow-up.
prev_release=""
if parent="$(git rev-parse -q --verify "$commit^" 2>/dev/null)"; then
  if parent_env="$(git show "$parent:versions.env" 2>/dev/null)"; then
    prev_release="$(printf '%s\n' "$parent_env" | sed -n 's/^RELEASE_VERSION=//p')"
  fi
fi
if [ "$prev_release" = "$RELEASE_VERSION" ]; then
  echo "validate-release-tag: tag commit $commit does not change RELEASE_VERSION; tag the release-prep commit that introduced $expected" >&2
  exit 1
fi

printf 'tag=%s\ncommit=%s\n' "$tag" "$commit"
