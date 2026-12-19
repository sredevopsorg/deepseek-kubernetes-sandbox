#!/usr/bin/env bash
# Decide whether a versions.env-only change actually needs an image build.
#
#   scripts/image-inputs-changed.sh <main|gateway> <base-ref> <head-ref>
#
# Prints "true" or "false". Known image inputs trigger a build; unrelated files
# in the same push do not. versions.env is compared per image because it also
# holds control-plane pins that neither image consumes. Missing/unavailable
# history is conservative: build.
set -euo pipefail
cd "$(dirname "$0")/.."

kind="${1:-}"
base="${2:-}"
head="${3:-}"

case "$kind" in
  main|gateway) ;;
  *) echo "usage: $0 <main|gateway> <base-ref> <head-ref>" >&2; exit 2 ;;
esac

if [ -z "$base" ] || [ -z "$head" ] || [ "$base" = 0000000000000000000000000000000000000000 ]; then
  echo true
  exit 0
fi

if ! changed="$(git diff --name-only "$base...$head" 2>/dev/null)"; then
  echo true
  exit 0
fi

relevant=false
while IFS= read -r file; do
  [ -n "$file" ] || continue
  case "$kind:$file" in
    main:Dockerfile|main:.dockerignore|main:scripts/build-args.sh|\
    main:.github/workflows/build-main.yaml|main:.github/workflows/_build-image.yaml)
      relevant=true ;;
    gateway:examples/dsh-agents-as-a-service/gateway/*|gateway:scripts/build-args.sh|\
    gateway:.github/workflows/build-gateway.yaml|gateway:.github/workflows/_build-image.yaml)
      relevant=true ;;
  esac
done <<< "$changed"

if [ "$relevant" = true ]; then
  echo true
  exit 0
fi

if ! printf '%s\n' "$changed" | grep -qx versions.env; then
  echo false
  exit 0
fi

if [ "$kind" = main ]; then
  keys=(DSH_REPO DSH_VERSION DSH_COMMIT PNPM_VERSION RELEASE_VERSION NODE_BUILD_IMAGE NODE_RUNTIME_IMAGE GHCR_IMAGE)
else
  keys=(GATEWAY_PYTHON_IMAGE RELEASE_VERSION GATEWAY_IMAGE)
fi

value_at() { # <ref> <key>
  git show "$1:versions.env" 2>/dev/null \
    | sed -n "s/^$2=//p" \
    | head -n1
}

for key in "${keys[@]}"; do
  if [ "$(value_at "$base" "$key")" != "$(value_at "$head" "$key")" ]; then
    echo true
    exit 0
  fi
done

echo false
