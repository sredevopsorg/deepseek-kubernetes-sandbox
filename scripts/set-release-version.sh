#!/usr/bin/env bash
# Set the repository release version and update the deployable image references
# that must point at that immutable image tag. The changelog and the release tag
# are separate release-preparation steps.
#
#   ./scripts/set-release-version.sh <semver>
set -euo pipefail
cd "$(dirname "$0")/.."

new_version="${1:-}"
if ! printf '%s' "$new_version" \
      | grep -qE '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'; then
  echo "usage: $0 <MAJOR.MINOR.PATCH[-prerelease]> (build metadata is not a container tag)" >&2
  exit 2
fi

# shellcheck source=/dev/null
. ./versions.env

old_tag="v$RELEASE_VERSION"
new_tag="v$new_version"
if [ "$old_tag" = "$new_tag" ]; then
  echo "set-release-version: already at $new_tag"
  exit 0
fi

sed -i "s/^RELEASE_VERSION=.*/RELEASE_VERSION=$new_version/" versions.env

# Only the manifests are pinned to a released image; documentation refers to
# versions.env instead of copying the tag. Keep every image reference in step.
while IFS= read -r file; do
  sed -i "s/:$old_tag\\b/:$new_tag/g" "$file"
done < <(git grep -l -F "$old_tag" -- 'examples/*/manifests/*' 'examples/*/manifests/**/*' || true)

echo "set-release-version: $old_tag -> $new_tag"
echo "set-release-version: generate CHANGELOG.md with git-cliff before opening the release PR"
