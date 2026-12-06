#!/usr/bin/env bash
# Verify that every version pin in the repository agrees with versions.env.
# Run by "make check" locally and by the CI lint job.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=/dev/null
. ./versions.env

IDENTITY="$DSH_VERSION"
if [ -n "${RELEASE_REVISION:-}" ]; then
  IDENTITY="$DSH_VERSION-$RELEASE_REVISION"
fi

fail=0
err() { echo "check-versions: $*" >&2; fail=1; }
expect() { # <file> <literal>
  if ! grep -Fq -- "$2" "$1"; then
    err "$1: expected to contain: $2"
  fi
}

# Main Dockerfile build args
expect Dockerfile "ARG DSH_VERSION=$DSH_VERSION"
expect Dockerfile "ARG DSH_COMMIT=$DSH_COMMIT"
expect Dockerfile "ARG PNPM_VERSION=$PNPM_VERSION"
expect Dockerfile "ARG RELEASE_REVISION=$RELEASE_REVISION"
expect Dockerfile "ARG NODE_BUILD_IMAGE=$NODE_BUILD_IMAGE"
expect Dockerfile "ARG NODE_RUNTIME_IMAGE=$NODE_RUNTIME_IMAGE"
# The build stage must fail closed when the tag no longer resolves to DSH_COMMIT.
expect Dockerfile "git -C /src rev-parse HEAD"

# video-explainer variant pins (all in versions.env, never inline in the Dockerfile).
expect Dockerfile "ARG VIDEO_EXPLAINER_PLUGIN_COMMIT=$VIDEO_EXPLAINER_PLUGIN_COMMIT"
expect Dockerfile "ARG HYPERFRAMES_VERSION=$HYPERFRAMES_VERSION"
expect Dockerfile "ARG NUMPY_VERSION=$NUMPY_VERSION"
expect Dockerfile "ARG KOKORO_ONNX_VERSION=$KOKORO_ONNX_VERSION"
expect Dockerfile "ARG SOUNDFILE_VERSION=$SOUNDFILE_VERSION"
expect Dockerfile "ARG UV_VERSION=$UV_VERSION"
expect Dockerfile "ARG UV_SHA256_AMD64=$UV_SHA256_AMD64"
expect Dockerfile "ARG KOKORO_MODEL_URL=$KOKORO_MODEL_URL"
expect Dockerfile "ARG KOKORO_MODEL_SHA256=$KOKORO_MODEL_SHA256"
expect Dockerfile "ARG KOKORO_VOICES_URL=$KOKORO_VOICES_URL"
expect Dockerfile "ARG KOKORO_VOICES_SHA256=$KOKORO_VOICES_SHA256"
expect Dockerfile "ARG THREE_JS_VERSION=$THREE_JS_VERSION"
expect Dockerfile "ARG THREE_JS_SHA256=$THREE_JS_SHA256"

# A targetless `docker build .` must keep producing the standard image: the
# standard stage has to be the last FROM in the file.
last_stage="$(grep -E '^FROM ' Dockerfile | tail -n 1)"
case "$last_stage" in
  *" AS standard") ;;
  *) err "Dockerfile: the last stage must be 'standard', found: $last_stage" ;;
esac
expect Dockerfile "FROM base AS video-explainer"

# The Makefile builds each target explicitly and passes every variant pin.
expect Makefile "--target \$(IMAGE_TARGET)"
expect Makefile "--target video-explainer"
expect Makefile "--build-arg HYPERFRAMES_VERSION=\$(HYPERFRAMES_VERSION)"
expect Makefile "--build-arg VIDEO_EXPLAINER_PLUGIN_COMMIT=\$(VIDEO_EXPLAINER_PLUGIN_COMMIT)"

# The variant is published as tags on GHCR_IMAGE; every workflow that builds it
# must read the suffix from versions.env instead of hard-coding "video-explainer".
for wf in build-main.yaml release.yaml; do
  expect ".github/workflows/$wf" "VIDEO_EXPLAINER_TAG_SUFFIX"
done

case "$VIDEO_EXPLAINER_TAG_SUFFIX" in
  ''|*/*|*:*|*' '*) err "versions.env: VIDEO_EXPLAINER_TAG_SUFFIX must be a non-empty tag suffix, got: ${VIDEO_EXPLAINER_TAG_SUFFIX:-<unset>}" ;;
esac

if ! printf '%s' "${VIDEO_EXPLAINER_PLUGIN_COMMIT:-}" | grep -qE '^[0-9a-f]{40}$'; then
  err "versions.env: VIDEO_EXPLAINER_PLUGIN_COMMIT must be a full 40-character commit SHA, got: ${VIDEO_EXPLAINER_PLUGIN_COMMIT:-<unset>}"
fi

# The baked model and toolchain assets are pinned by content hash, not by URL.
for sha_var in UV_SHA256_AMD64 KOKORO_MODEL_SHA256 KOKORO_VOICES_SHA256 THREE_JS_SHA256; do
  sha_value="${!sha_var:-}"
  if ! printf '%s' "$sha_value" | grep -qE '^[0-9a-f]{64}$'; then
    err "versions.env: $sha_var must be a 64-character SHA-256, got: ${sha_value:-<unset>}"
  fi
done

# The variant documentation quotes the published tags.
expect docs/video-explainer-image.md "$IDENTITY-$VIDEO_EXPLAINER_TAG_SUFFIX"

# Example gateway build base image
expect examples/dsh-agents-as-a-service/gateway/Dockerfile \
  "ARG GATEWAY_PYTHON_IMAGE=$GATEWAY_PYTHON_IMAGE"

# Local configuration mirrored for humans
expect .env.sample "DSH_VERSION=$DSH_VERSION"
expect .env.sample "DSH_COMMIT=$DSH_COMMIT"
expect .env.sample "PNPM_VERSION=$PNPM_VERSION"
expect .env.sample "RELEASE_REVISION=$RELEASE_REVISION"

# Human-facing docs embed the resolved commit in the build example and table.
expect docs/main-image.md "$DSH_COMMIT"
expect docs/versioning.md "$DSH_COMMIT"
# ... and the digest-pinned Node.js base images those docs quote.
expect docs/main-image.md "$NODE_BUILD_IMAGE"
expect docs/main-image.md "$NODE_RUNTIME_IMAGE"
expect docs/versioning.md "$NODE_BUILD_IMAGE"
expect docs/versioning.md "$NODE_RUNTIME_IMAGE"

# Every container image is pinned to an immutable multi-arch index digest, not
# a mutable tag. This is a supply-chain invariant: don't "fix" a failing check
# by dropping the digest.
for image_var in NODE_BUILD_IMAGE NODE_RUNTIME_IMAGE GATEWAY_PYTHON_IMAGE OAUTH2_PROXY_IMAGE; do
  image_value="${!image_var:-}"
  if ! printf '%s' "$image_value" | grep -qE '@sha256:[0-9a-f]{64}$'; then
    err "versions.env: $image_var must be digest-pinned (name:tag@sha256:<64 hex>), got: ${image_value:-<unset>}"
  fi
done

if ! printf '%s' "${DSH_COMMIT:-}" | grep -qE '^[0-9a-f]{40}$'; then
  err "versions.env: DSH_COMMIT must be a full 40-character commit SHA, got: ${DSH_COMMIT:-<unset>}"
fi

# Build entrypoints must pass DSH_COMMIT rather than trusting the tag alone.
expect Makefile "--build-arg DSH_COMMIT=\$(DSH_COMMIT)"
for wf in build-main.yaml release.yaml ci-image.yaml; do
  expect ".github/workflows/$wf" "DSH_COMMIT="
done

# Image references in the example manifests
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

# Build tooling must read versions.env instead of hard-coding a version.
# (scripts/ is excluded: set-version.sh documents usage examples in comments.)
while IFS= read -r hit; do
  [ -n "$hit" ] || continue
  err "hard-coded version outside versions.env: $hit"
done < <(grep -rnE 'dsh-v[0-9]' .github/workflows Makefile 2>/dev/null || true)

# Prose may mention versions, but only the current identity, its base tag or the
# video-explainer variant's suffixed identity tag.
while IFS= read -r token; do
  [ -n "$token" ] || continue
  case "$token" in
    "$IDENTITY"|"$DSH_VERSION"|"$IDENTITY-$VIDEO_EXPLAINER_TAG_SUFFIX") ;;
    *) err "stale version reference in docs: $token" ;;
  esac
done < <(grep -rhoE 'dsh-v[0-9][A-Za-z0-9._-]*' \
  --include='*.md' --exclude-dir=.git --exclude-dir=.venv --exclude-dir=.uvcache \
  --exclude=CHANGELOG.md . | sort -u)

if [ "$fail" -ne 0 ]; then
  echo "check-versions: FAILED" >&2
  exit 1
fi
echo "check-versions: ok ($IDENTITY)"
