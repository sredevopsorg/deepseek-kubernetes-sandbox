#!/usr/bin/env bash
# Promote the exact images built for a release tag's commit.
#
#   scripts/promote-release.sh <vX.Y.Z[-prerelease]>
#
# The source images are <image>:sha-<full commit>, published by the main-channel
# build. Both images and both target version tags are validated before any tag
# is written. Existing version tags are never moved.
set -euo pipefail
cd "$(dirname "$0")/.."

tag="${1:-}"
if [ -z "$tag" ]; then
  echo "usage: $0 <vX.Y.Z[-prerelease]>" >&2
  exit 2
fi

# shellcheck source=/dev/null
. ./versions.env

commit="$(git rev-list -n1 "refs/tags/$tag")"
images=("$GHCR_IMAGE" "$GATEWAY_IMAGE")
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

check_labels() { # <image-ref> <platform> <require-dsh-labels>
  local ref="$1" platform="$2" require_dsh="$3" pair key expected actual labels
  local -a pairs
  pairs=(
    "org.opencontainers.image.revision:$commit" \
    "org.opencontainers.image.version:$tag" \
  )
  if [ "$require_dsh" = 1 ]; then
    pairs+=(
      "io.sredevopsorg.dsh.version:$DSH_VERSION"
      "io.sredevopsorg.dsh.commit:$DSH_COMMIT"
    )
  fi
  if ! labels="$(./scripts/image-labels.py "$ref" --platform "$platform")"; then
    return 1
  fi
  for pair in "${pairs[@]}"; do
    key="${pair%%:*}"
    expected="${pair#*:}"
    actual="$(printf '%s' "$labels" | jq -r --arg key "$key" '.[$key] // empty')"
    if [ "$actual" != "$expected" ]; then
      echo "::error::$ref ($platform) $key is '$actual', expected '$expected'" >&2
      return 1
    fi
  done
}

echo "Release $tag at commit $commit"

# Preflight: every source must exist with the expected labels, and every
# existing target must already point at that exact source digest.
for i in "${!images[@]}"; do
  image="${images[$i]}"
  source_ref="$image:sha-$commit"
  target_ref="$image:$tag"
  require_dsh=0
  [ "$i" -eq 0 ] && require_dsh=1

  if ! source_digest="$(./scripts/image-labels.py "$source_ref" --digest)"; then
    echo "::error::$source_ref is missing; wait for the main build of $commit to succeed, then rerun" >&2
    exit 1
  fi
  for platform in linux/amd64 linux/arm64; do
    if ! check_labels "$source_ref" "$platform" "$require_dsh"; then
      exit 1
    fi
  done
  printf '%s\n' "$source_digest" > "$tmp/source-$i"

  if ! target_digest="$(./scripts/image-labels.py "$target_ref" --digest --missing-ok)"; then
    echo "::error::could not determine whether $target_ref exists; refusing to risk moving immutable tag" >&2
    exit 1
  fi
  if [ -z "$target_digest" ]; then
    printf 'missing\n' > "$tmp/state-$i"
  elif [ "$target_digest" != "$source_digest" ]; then
    echo "::error::$target_ref already exists at $target_digest, not $source_digest; refusing to move an immutable tag" >&2
    exit 1
  else
    echo "already published: $target_ref -> $source_digest"
    printf 'existing\n' > "$tmp/state-$i"
  fi
done

# Publish only after all preflight checks passed. A rerun repairs a partial
# publication because the tags it already wrote resolve to the same digests.
for i in "${!images[@]}"; do
  image="${images[$i]}"
  source_ref="$image:sha-$commit"
  target_ref="$image:$tag"
  source_digest="$(cat "$tmp/source-$i")"
  require_dsh=0
  [ "$i" -eq 0 ] && require_dsh=1

  if [ "$(cat "$tmp/state-$i")" = missing ]; then
    docker buildx imagetools create --tag "$target_ref" "$image@$source_digest"
  fi

  # imagetools copies the whole index, including SBOM/provenance descriptors.
  docker buildx imagetools inspect --raw "$image@$source_digest" > "$tmp/source-index.json"
  docker buildx imagetools inspect --raw "$target_ref" > "$tmp/target-index.json"
  if [ "$(jq '.manifests | length' "$tmp/source-index.json")" != \
       "$(jq '.manifests | length' "$tmp/target-index.json")" ]; then
    echo "::error::$target_ref lost descriptors while being promoted" >&2
    exit 1
  fi
  for platform in linux/amd64 linux/arm64; do
    if ! check_labels "$target_ref" "$platform" "$require_dsh"; then
      exit 1
    fi
  done
  echo "$target_ref -> $source_digest"
done
