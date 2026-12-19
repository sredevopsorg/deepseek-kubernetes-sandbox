#!/usr/bin/env bash
# Print the complete build-argument set for an image as KEY=VALUE lines.
#
# This is the one place that maps versions.env to Docker build args. The
# Makefile, the PR image check and the publishing workflows all consume it, so
# a pin is never repeated in a workflow or in a Dockerfile default.
#
#   scripts/build-args.sh main
#   scripts/build-args.sh gateway
#
# VCS_REF is taken from the environment when set (CI passes the commit being
# built) and otherwise from the local worktree.
set -euo pipefail
cd "$(dirname "$0")/.."

kind="${1:-}"
case "$kind" in
  main|gateway) ;;
  *) echo "usage: $0 <main|gateway>" >&2; exit 2 ;;
esac

# shellcheck source=/dev/null
. ./versions.env

vcs_ref="${VCS_REF:-$(git rev-parse --short HEAD 2>/dev/null || echo unknown)}"

emit() { # <name> <value>
  if [ -z "${2:-}" ]; then
    echo "build-args: $1 is empty" >&2
    exit 1
  fi
  printf '%s=%s\n' "$1" "$2"
}

if [ "$kind" = main ]; then
  emit NODE_BUILD_IMAGE "$NODE_BUILD_IMAGE"
  emit NODE_RUNTIME_IMAGE "$NODE_RUNTIME_IMAGE"
  emit DSH_REPO "$DSH_REPO"
  emit DSH_VERSION "$DSH_VERSION"
  emit DSH_COMMIT "$DSH_COMMIT"
  emit PNPM_VERSION "$PNPM_VERSION"
  emit RELEASE_VERSION "$RELEASE_VERSION"
  emit VCS_REF "$vcs_ref"
else
  emit GATEWAY_PYTHON_IMAGE "$GATEWAY_PYTHON_IMAGE"
fi
