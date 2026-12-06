#!/usr/bin/env bash
# Emit the version facts workflows derive from versions.env, so every workflow
# parses the pins in exactly one place instead of repeating the same shell block.
#
#   ./scripts/read-versions.sh --github-output   # job outputs, append to $GITHUB_OUTPUT
#   ./scripts/read-versions.sh --env             # pins as KEY=VALUE, append to $GITHUB_ENV
#
# --github-output prints the lowercase keys the reusable build workflows consume:
#   identity, dsh_version, dsh_commit, pnpm_version, release_revision,
#   ghcr_image, gateway_image
#
# --env prints every pin from versions.env unchanged (comments dropped) plus the
# derived IDENTITY, for jobs that need the control-plane versions too.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=/dev/null
source ./versions.env

identity="$DSH_VERSION"
[ -z "${RELEASE_REVISION:-}" ] || identity="$DSH_VERSION-$RELEASE_REVISION"

case "${1:-}" in
  --github-output)
    {
      echo "identity=$identity"
      echo "dsh_version=$DSH_VERSION"
      echo "dsh_commit=$DSH_COMMIT"
      echo "pnpm_version=$PNPM_VERSION"
      echo "release_revision=${RELEASE_REVISION:-}"
      echo "ghcr_image=$GHCR_IMAGE"
      echo "gateway_image=$GATEWAY_IMAGE"
    }
    ;;
  --env)
    while IFS= read -r line; do
      case "$line" in ''|'#'*) continue ;; esac
      printf '%s\n' "$line"
    done < versions.env
    printf 'IDENTITY=%s\n' "$identity"
    ;;
  *)
    echo "usage: $0 [--github-output|--env]" >&2
    exit 2
    ;;
esac
