#!/usr/bin/env bash
# Verify the release-prep invariant before a release PR opens: versions.env's
# RELEASE_VERSION has a generated CHANGELOG.md section. The release tag must
# point at the commit that introduced that version, which is enforced when the
# tag is validated by scripts/validate-release-tag.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=/dev/null
. ./versions.env

tag="v$RELEASE_VERSION"
if ! ./scripts/changelog-section.sh "$tag" >/dev/null 2>&1; then
  echo "check-release-prep: CHANGELOG.md has no section for $tag; run 'git-cliff --tag $tag --output CHANGELOG.md' before opening the release PR" >&2
  exit 1
fi
echo "check-release-prep: ok ($tag)"
