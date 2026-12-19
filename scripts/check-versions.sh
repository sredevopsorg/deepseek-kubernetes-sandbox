#!/usr/bin/env bash
# Verify the pins that must agree for a release. Run by "make check" locally and
# by the CI lint job.
#
# Build inputs have one source (versions.env, mapped to Docker args by
# scripts/build-args.sh), so there are no copied defaults or prose versions to
# compare. The checks that remain protect the release artifact.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=/dev/null
. ./versions.env

IDENTITY="v${RELEASE_VERSION}"

fail=0
err() { echo "check-versions: $*" >&2; fail=1; }
expect() { # <file> <literal>
  if ! grep -Fq -- "$2" "$1"; then
    err "$1: expected to contain: $2"
  fi
}

if ! printf '%s' "$RELEASE_VERSION" \
      | grep -qE '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$'; then
  err "versions.env: RELEASE_VERSION must be SemVer without build metadata, got: ${RELEASE_VERSION:-<unset>}"
fi

if ! printf '%s' "${DSH_COMMIT:-}" | grep -qE '^[0-9a-f]{40}$'; then
  err "versions.env: DSH_COMMIT must be a full 40-character commit SHA, got: ${DSH_COMMIT:-<unset>}"
fi

# The build stage must fail closed when the upstream ref no longer resolves to
# the pinned commit. This is the reproducibility check for the DSH source.
expect Dockerfile "git -C /src rev-parse HEAD"

# The one mapping from versions.env to Docker build args must carry the source
# pin and release version; Dockerfiles deliberately have no copied defaults.
if main_args="$(./scripts/build-args.sh main 2>/dev/null)"; then
  for key in DSH_VERSION DSH_COMMIT RELEASE_VERSION; do
    if ! printf '%s\n' "$main_args" | grep -q "^$key="; then
      err "scripts/build-args.sh main: missing $key"
    fi
  done
else
  err "scripts/build-args.sh main failed"
fi

# Every container base image is pinned to an immutable multi-arch index digest,
# not a mutable tag. This is a supply-chain invariant: don't "fix" a failing
# check by dropping the digest.
for image_var in NODE_BUILD_IMAGE NODE_RUNTIME_IMAGE GATEWAY_PYTHON_IMAGE OAUTH2_PROXY_IMAGE; do
  image_value="${!image_var:-}"
  if ! printf '%s' "$image_value" | grep -qE '@sha256:[0-9a-f]{64}$'; then
    err "versions.env: $image_var must be digest-pinned (name:tag@sha256:<64 hex>), got: ${image_value:-<unset>}"
  fi
done

# Build tooling must read versions.env instead of hard-coding the DSH ref.
while IFS= read -r hit; do
  [ -n "$hit" ] || continue
  err "hard-coded DSH version outside versions.env: $hit"
done < <(grep -rnE 'dsh-v[0-9]' .github/workflows Makefile 2>/dev/null || true)

# Deployable manifests must use the release being prepared. Documentation refers
# to versions.env instead of copying the moving value.
for f in \
  examples/dsh-agents-as-a-service/manifests/base/10-sandboxtemplate.yaml \
  examples/minimal-single-tenant/manifests/10-sandboxtemplate.yaml; do
  expect "$f" "image: $GHCR_IMAGE:$IDENTITY"
done
expect examples/dsh-agents-as-a-service/manifests/base/50-gateway.yaml "image: $GATEWAY_IMAGE:$IDENTITY"

# The oauth2-proxy exposure variant pins the digest, not the mutable tag.
expect examples/dsh-agents-as-a-service/manifests/exposure/gateway-api-sso/72-oauth2-proxy.yaml \
  "image: $OAUTH2_PROXY_IMAGE"

# The gateway image must live below the repository image (one package per
# example component, no unrelated top-level packages).
case "$GATEWAY_IMAGE" in
  "$GHCR_IMAGE"/*) ;;
  *) err "GATEWAY_IMAGE ($GATEWAY_IMAGE) must be nested below GHCR_IMAGE ($GHCR_IMAGE)" ;;
esac

if [ "$fail" -ne 0 ]; then
  echo "check-versions: FAILED" >&2
  exit 1
fi
echo "check-versions: ok ($IDENTITY)"
