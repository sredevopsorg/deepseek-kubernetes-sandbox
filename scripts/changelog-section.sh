#!/usr/bin/env bash
# Print the CHANGELOG.md section for a release tag. The section must already
# have been committed in the release-prep pull request; this script never edits
# the file.
#
#   scripts/changelog-section.sh <vX.Y.Z[-prerelease]>
set -euo pipefail
cd "$(dirname "$0")/.."

tag="${1:-}"
case "$tag" in
  v[0-9]*) ;;
  *) echo "usage: $0 <vX.Y.Z[-prerelease]>" >&2; exit 2 ;;
esac

section="$(awk -v tag="$tag" '
  BEGIN { prefix = "## [" tag "]" }
  index($0, prefix) == 1 { printing = 1; print; next }
  printing && index($0, "## [") == 1 { exit }
  printing { print }
' CHANGELOG.md)"

if [ -z "$section" ]; then
  echo "changelog-section: CHANGELOG.md has no section for $tag; prepare the release changelog first" >&2
  exit 1
fi
printf '%s\n' "$section"
