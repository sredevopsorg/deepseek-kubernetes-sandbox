#!/usr/bin/env bash
# Update the upstream DSH pin in versions.env. This never changes the
# repository release version (RELEASE_VERSION), the image tags or the manifests:
# a DSH upgrade becomes part of the next release when that release is prepared.
#
#   ./scripts/set-dsh-version.sh <upstream-ref>
set -euo pipefail
cd "$(dirname "$0")/.."

new_version="${1:-}"
case "$new_version" in
  dsh-v[0-9]*) ;;
  *) echo "usage: $0 <dsh-vX.Y.Z>" >&2; exit 2 ;;
esac

# shellcheck source=/dev/null
. ./versions.env

if [ "$new_version" = "$DSH_VERSION" ]; then
  echo "set-dsh-version: versions.env already pins $new_version ($DSH_COMMIT)"
  exit 0
fi

if ! refs="$(git ls-remote --tags --exit-code "$DSH_REPO" \
      "refs/tags/$new_version^{}" "refs/tags/$new_version")"; then
  echo "set-dsh-version: upstream tag '$new_version' not found in $DSH_REPO" >&2
  exit 1
fi

new_commit="$(printf '%s\n' "$refs" \
  | awk -v t="refs/tags/$new_version^{}" '$2 == t {print $1}' | head -n1)"
if [ -z "$new_commit" ]; then
  new_commit="$(printf '%s\n' "$refs" \
    | awk -v t="refs/tags/$new_version" '$2 == t {print $1}' | head -n1)"
fi
if ! printf '%s' "$new_commit" | grep -qE '^[0-9a-f]{40}$'; then
  echo "set-dsh-version: could not resolve a commit for '$new_version'" >&2
  exit 1
fi

sed -i "s/^DSH_VERSION=.*/DSH_VERSION=$new_version/" versions.env
sed -i "s/^DSH_COMMIT=.*/DSH_COMMIT=$new_commit/" versions.env

echo "set-dsh-version: DSH_VERSION=$new_version"
echo "set-dsh-version: DSH_COMMIT=$new_commit"
echo "set-dsh-version: RELEASE_VERSION is unchanged; run make check and review the diff"
