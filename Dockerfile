# syntax=docker/dockerfile:1.7
#
# The primary artifact of this repository: DeepSeek Harness Web (dsh web),
# packaged as a slim, non-root, multi-arch runtime image.
#
# Targets (see docs/main-image.md and docs/video-explainer-image.md):
#   standard          the image above; the default target (`docker build .`)
#   video-explainer   standard plus the offline prerequisites for the
#                     @sredevopsorg/dsh-video-explainer plugin (amd64 only)
#
# Stage layout: build -> base -> video-explainer-tools -> video-explainer ->
# standard. `base` and `build` are shared by both targets, so one commit
# compiles DSH once and both images reuse the same layers. The variant's heavy
# tool layers sit in `video-explainer-tools`, which does not depend on the DSH
# compile: that keeps them cached across DSH bumps and lets you build and smoke
# test the toolchain alone with `--target video-explainer-tools`. `standard` is
# declared last because the last stage is what a targetless `docker build .`
# produces.
#
# Build args (all pinned in versions.env, verified by scripts/check-versions.sh):
#   DSH_REPO              upstream git remote to package
#   DSH_VERSION           upstream git ref to build (tag or branch)
#   DSH_COMMIT            full commit SHA DSH_VERSION must resolve to
#   RELEASE_REVISION      optional repository revision label (r2, r3, ...)
#   PNPM_VERSION          pnpm used to build DSH
#   VCS_REF               this repository's commit, recorded in OCI labels
#   NODE_BUILD_IMAGE      node image used to build DSH (pinned by digest)
#   NODE_RUNTIME_IMAGE    node image used at runtime (pinned by digest)
# The video-explainer target adds HYPERFRAMES_VERSION, UV_*, NUMPY_VERSION,
# KOKORO_*, SOUNDFILE_VERSION, THREE_JS_* and VIDEO_EXPLAINER_PLUGIN_COMMIT.
ARG NODE_BUILD_IMAGE=docker.io/node:24-trixie@sha256:6e5d4c38403930b420404f190be8563396dca2bd156a6cb4722707b0efcf6fc1
ARG NODE_RUNTIME_IMAGE=docker.io/node:24-trixie-slim@sha256:af02d57b57719b9657a45199a79264a9437940cd55b3c7b3fc99615654f124a0

# ---------------------------------------------------------------------------
# Build stage: clone DSH at the pinned ref, build, and package the CLI.
# ---------------------------------------------------------------------------
FROM $NODE_BUILD_IMAGE AS build

ARG DSH_REPO=https://github.com/deepseek-ai/deepseek-harness.git
ARG DSH_VERSION=dsh-v0.2.2-rc.5
ARG DSH_COMMIT=9c2670d3bce5275e0d1610272958121af87787bb
ARG PNPM_VERSION=11.28.5

ENV CI=true \
    NODE_OPTIONS=--max-old-space-size=4096

RUN corepack enable \
 && corepack prepare "pnpm@$PNPM_VERSION" --activate

WORKDIR /src

# Clone the pinned ref and fail closed unless it resolves to DSH_COMMIT. A moved
# tag would otherwise silently change what the image packages.
RUN git clone --single-branch --branch "$DSH_VERSION" "$DSH_REPO" . \
 && actual="$(git -C /src rev-parse HEAD)" \
 && if [ "$actual" != "$DSH_COMMIT" ]; then \
      echo "error: $DSH_REPO $DSH_VERSION resolved to $actual, expected DSH_COMMIT $DSH_COMMIT" >&2; \
      echo "error: update DSH_VERSION/DSH_COMMIT in versions.env with scripts/set-version.sh" >&2; \
      exit 1; \
    fi

# The pnpm store is a BuildKit cache mount rather than a layer: it makes local
# rebuilds reuse downloaded packages without shipping the store in the image,
# and in CI the layer cache (type=gha) still covers it.
RUN --mount=type=cache,id=dsh-pnpm-store,target=/pnpm-store \
    pnpm install --frozen-lockfile --store-dir=/pnpm-store

RUN pnpm run build

# ── Package the CLI with pnpm pack ───────────────────────────────────────
RUN mkdir -p /opt/dsh \
 && pnpm --filter @deepseek-ai/dsh pack \
        --pack-destination /opt \
        --config.ignore-scripts=true \
 && mv /opt/deepseek-ai-dsh-*.tgz /opt/dsh.tgz \
 && tar -xzf /opt/dsh.tgz -C /opt/dsh --strip-components=1 \
 && rm /opt/dsh.tgz

# ── Production install with npm ──────────────────────────────────────────
RUN --mount=type=cache,id=dsh-npm-cache,target=/root/.npm \
    cd /opt/dsh \
 && npm install --omit=dev --no-audit --no-fund \
 && test -f lib/bin.js \
 && node lib/bin.js web --help >/dev/null

# ---------------------------------------------------------------------------
# Base runtime stage shared by both targets. It holds everything `standard`
# ships today except the packaged CLI itself, so the video-explainer target can
# add its layers without invalidating them on every DSH version bump.
# ---------------------------------------------------------------------------
FROM $NODE_RUNTIME_IMAGE AS base

ARG DSH_VERSION=dsh-v0.2.2-rc.5
ARG RELEASE_REVISION=
ARG PNPM_VERSION=11.28.5
ARG VCS_REF=unknown

LABEL org.opencontainers.image.title="DeepSeek Harness Web packaged by SREDevOps.org" \
      org.opencontainers.image.description="DeepSeek Harness Web (dsh web) as a slim, non-root, Kubernetes-ready image" \
      org.opencontainers.image.source="https://github.com/sredevopsorg/deepseek-kubernetes-sandbox" \
      org.opencontainers.image.version="$DSH_VERSION" \
      org.opencontainers.image.revision="$VCS_REF" \
      org.opencontainers.image.licenses="MIT" \
      io.sredevopsorg.dsh.version="$DSH_VERSION" \
      io.sredevopsorg.release.revision="$RELEASE_REVISION" \
      io.sredevopsorg.image.variant="standard"

ENV NODE_ENV=production \
    HOME=/home/node/.dsh/workspace \
    DSH_HOME=/home/node/.dsh \
    DSH_PORT=3080 \
    PNPM_HOME=/home/node/.dsh/workspace/.local/share/pnpm \
    PATH="/app/node_modules/.bin:/home/node/.dsh/workspace/.local/share/pnpm/bin:$PATH"

# git/ripgrep/jq/yq/curl/gh are deliberate agent tooling parity: a sandboxed DSH
# instance expects the usual developer CLI. tini reaps signals for a clean stop.
# bubblewrap is DSH's first-choice command-sandbox runner on Linux. It ships
# unsetuid, so it needs unprivileged user namespaces plus the namespace/mount
# syscalls; a hardened pod (all capabilities dropped, RuntimeDefault seccomp)
# usually cannot create one, which is why DSH then falls back to Landlock and,
# when that is unavailable too, to DSH_PERMISSION_MODE=danger-full-access.
RUN export DEBIAN_FRONTEND=noninteractive && \
    apt-get update && \
    apt-get install -y --no-install-recommends --no-install-suggests \
      ca-certificates \
      git \
      ripgrep \
      jq \
      yq \
      curl \
      wget \
      tini \
      gh \
      bubblewrap \
      python3 \
      python3-pip \
      python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get autoclean -y

RUN install -d -o node -g node -m 0775 "$HOME" "$DSH_HOME"

RUN corepack enable && \
    corepack prepare "pnpm@$PNPM_VERSION" --activate && \
    pnpm --version

COPY <<'EOF' /usr/local/bin/dsh-entrypoint
#!/bin/sh
set -eu
: "${HOME:=/home/node/.dsh/workspace}"
: "${DSH_HOME:=/home/node/.dsh}"
: "${DSH_PORT:=3080}"
: "${DSH_HOST:=}"
: "${DSH_TRUSTED_HOSTS:=}"
DSH_PUBLIC_URL="${DSH_PUBLIC_URL-http://localhost:${DSH_PORT}}"

# Image variants may ship baked caches outside DSH_HOME (which is a volume, so
# anything baked under it is shadowed at runtime). The hook seeds those paths
# into $HOME on first start; it does not exist in the standard image.
if [ -x /usr/local/bin/dsh-variant-prepare ]; then
  /usr/local/bin/dsh-variant-prepare
fi

# DSH rejects wildcard hosts. Pick the container/pod's first non-loopback IPv4.
if [ -z "$DSH_HOST" ]; then
  DSH_HOST="$(node -e 'const os=require("os"); const ifaces=Object.values(os.networkInterfaces()).flat(); const addr=ifaces.find(v=>v&&v.family==="IPv4"&&!v.internal); if(!addr){process.exit(1)} process.stdout.write(addr.address)')"
fi

if [ -n "$DSH_PUBLIC_URL" ]; then
  set -- --public-url "$DSH_PUBLIC_URL" "$@"
fi

# Additional trusted hosts (e.g. the public gateway host behind a proxy).
# DSH Host/Origin-fences /api: without this, requests forwarded with the
# browser's Host header are rejected. Accepts comma- or space-separated names;
# localhost/127.0.0.1 are always trusted below.
old_ifs="$IFS"
IFS=', '
for trusted_host in $DSH_TRUSTED_HOSTS; do
  [ -n "$trusted_host" ] || continue
  set -- "$@" --trusted-host "$trusted_host"
done
IFS="$old_ifs"

exec node /app/lib/bin.js web \
  --no-open \
  --host "$DSH_HOST" \
  --port "$DSH_PORT" \
  --trusted-host localhost \
  --trusted-host 127.0.0.1 \
  "$@"
EOF

RUN chmod 0755 /usr/local/bin/dsh-entrypoint

USER node
ENV HOME=/home/node/.dsh/workspace DSH_HOME=/home/node/.dsh PNPM_HOME=/home/node/.dsh/workspace/.local/share/pnpm
VOLUME ["/home/node/.dsh"]
WORKDIR /home/node/.dsh/workspace

EXPOSE 3080
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/dsh-entrypoint"]

# ---------------------------------------------------------------------------
# video-explainer toolchain: everything the @sredevopsorg/dsh-video-explainer
# plugin's preflight asks for except Blender and yt-dlp, baked so the first
# render works without egress. Declared before `standard` so the default
# target stays the standard image.
#
# Everything heavy lives in /opt/video-explainer, never under $HOME: HOME is
# /home/node/.dsh/workspace, which is a volume in every deployment, so baked
# files there would be hidden. /usr/local/bin/dsh-variant-prepare symlinks the
# three $HOME cache paths the plugin hard-codes to the baked copies at start.
# ---------------------------------------------------------------------------
FROM base AS video-explainer-tools

ARG DSH_VERSION=dsh-v0.2.2-rc.5
ARG RELEASE_REVISION=
ARG VCS_REF=unknown
ARG VIDEO_EXPLAINER_PLUGIN_COMMIT=7319349195be7ad4cc19fb5fcf7e989ed88273cb
ARG HYPERFRAMES_VERSION=0.9.79
ARG NUMPY_VERSION=2.3.4
ARG KOKORO_ONNX_VERSION=0.4.9
ARG SOUNDFILE_VERSION=0.13.1
ARG UV_VERSION=0.13.13
ARG UV_SHA256_AMD64=f5721ccf97321af0b405ca7d615a830a332848e3dfb293bcd93e95c829ab37a9
ARG KOKORO_MODEL_URL=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
ARG KOKORO_MODEL_SHA256=7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5
ARG KOKORO_VOICES_URL=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
ARG KOKORO_VOICES_SHA256=bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d
ARG THREE_JS_VERSION=0.149.0
ARG THREE_JS_SHA256=8a5f7249903b54d30f79f708699d2fed2d6a1d0741a4cd41377d1f01bb5a2271

LABEL org.opencontainers.image.description="DeepSeek Harness Web (dsh web) with the offline video-explainer toolchain: ffmpeg, HyperFrames + pinned Chrome, Kokoro voiceover and Parakeet alignment" \
      io.sredevopsorg.image.variant="video-explainer" \
      io.sredevopsorg.video-explainer.hyperframes="$HYPERFRAMES_VERSION" \
      io.sredevopsorg.video-explainer.plugin-commit="$VIDEO_EXPLAINER_PLUGIN_COMMIT"

# Only the amd64 path is baked today: chrome-for-testing publishes no
# linux/arm64 headless shell and the arm64 source needs its own pins. Fail
# here instead of publishing an image whose first render cannot work.
ARG TARGETARCH
RUN [ "$TARGETARCH" = "amd64" ] || { \
      echo "error: the video-explainer variant is linux/amd64 only for now (TARGETARCH='$TARGETARCH')." >&2; \
      echo "error: add an arm64 browser source and arm64 uv/Kokoro digests before building it." >&2; \
      exit 1; \
    }

USER root

# FFmpeg (audio mixing, encoding, QA probing), espeak-ng (non-English Kokoro
# phonemes) and the Debian runtime libraries headless Chrome needs. The list
# follows HyperFrames' own linuxDeps check (libnss3 ... libasound2) plus the
# fonts its caption rendering expects. Only the essentials for a headless
# shell, so no GTK/X11 desktop stack.
RUN export DEBIAN_FRONTEND=noninteractive && \
    apt-get update && \
    apt-get install -y --no-install-recommends --no-install-suggests \
      ffmpeg \
      espeak-ng \
      fontconfig \
      unzip \
      xz-utils \
      libnss3 \
      libnspr4 \
      libatk1.0-0t64 \
      libatk-bridge2.0-0t64 \
      libcups2t64 \
      libdrm2 \
      libxkbcommon0 \
      libatspi2.0-0t64 \
      libxcomposite1 \
      libxdamage1 \
      libxfixes3 \
      libxrandr2 \
      libgbm1 \
      libpango-1.0-0 \
      libpangocairo-1.0-0 \
      libcairo2 \
      libasound2t64 \
      libxshmfence1 \
      fonts-dejavu-core \
      fonts-liberation \
      fonts-noto-core \
      fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get autoclean -y \
    && fc-cache -f

# uv provisions and drives the plugin's Python environment. Installed from the
# pinned release tarball with its SHA-256, not from a package index.
RUN set -eu; \
    curl -fsSL -o /tmp/uv.tar.gz \
      "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"; \
    printf '%s  %s\n' "${UV_SHA256_AMD64}" /tmp/uv.tar.gz > /tmp/uv.sha256; \
    sha256sum -c /tmp/uv.sha256; \
    tar -xzf /tmp/uv.tar.gz -C /tmp; \
    install -m 0755 /tmp/uv-x86_64-unknown-linux-gnu/uv /tmp/uv-x86_64-unknown-linux-gnu/uvx /usr/local/bin/; \
    rm -rf /tmp/uv.tar.gz /tmp/uv.sha256 /tmp/uv-x86_64-unknown-linux-gnu; \
    uv --version

# A node-owned tree so every baked cache is writable at runtime: HyperFrames
# keeps render locks and its transcode cache here, and refuses caches another
# account can write to. The parent itself must be node-owned too: uv creates
# the venv and its Python inside it while running as node.
RUN install -d -o node -g node -m 0755 \
      /opt/video-explainer \
      /opt/video-explainer/home \
      /opt/video-explainer/python \
      /opt/video-explainer/uv-cache

USER node

# Bake as the node user with a throwaway HOME so npm/npx caches, Chrome and the
# models land in /opt/video-explainer/home instead of the image's $HOME, which
# is a volume mount at runtime.
ENV HOME=/opt/video-explainer/home \
    UV_PYTHON_INSTALL_DIR=/opt/video-explainer/python \
    UV_CACHE_DIR=/opt/video-explainer/uv-cache

# The venv the plugin's scripts.python launcher uses (VIDEO_EXPLAINER_VENV).
# uv fetches its own CPython 3.12, so this does not depend on Debian's wheels.
RUN uv venv --python 3.12 /opt/video-explainer/venv && \
    uv pip install --python /opt/video-explainer/venv/bin/python \
      "numpy==${NUMPY_VERSION}" \
      "kokoro-onnx==${KOKORO_ONNX_VERSION}" \
      "soundfile==${SOUNDFILE_VERSION}" && \
    /opt/video-explainer/venv/bin/python -c \
      'import numpy, soundfile; import kokoro_onnx; print("numpy", numpy.__version__)'

# HyperFrames installs into the npx cache (which the plugin's hf_cmd fast path
# globs) and its pinned headless Chrome into the HyperFrames cache.
RUN npx -y "hyperframes@${HYPERFRAMES_VERSION}" --version && \
    npx -y "hyperframes@${HYPERFRAMES_VERSION}" browser ensure

# Parakeet is the word-alignment model narrate.py installs on demand; pre-bake
# it so `Voice:` narration needs no download.
RUN npx -y "hyperframes@${HYPERFRAMES_VERSION}" models install parakeet

# Kokoro voiceover model + voice bank at the paths both HyperFrames and the
# plugin's in-process fast path expect. Pinned by SHA-256, not just by URL.
RUN set -eu; \
    tts_dir=/opt/video-explainer/home/.cache/hyperframes/tts; \
    mkdir -p "$tts_dir/models" "$tts_dir/voices"; \
    curl -fsSL -o "$tts_dir/models/kokoro-v1.0.onnx" "$KOKORO_MODEL_URL"; \
    printf '%s  %s\n' "${KOKORO_MODEL_SHA256}" "$tts_dir/models/kokoro-v1.0.onnx" > /tmp/kokoro.sha256; \
    sha256sum -c /tmp/kokoro.sha256; \
    curl -fsSL -o "$tts_dir/voices/voices-v1.0.bin" "$KOKORO_VOICES_URL"; \
    printf '%s  %s\n' "${KOKORO_VOICES_SHA256}" "$tts_dir/voices/voices-v1.0.bin" > /tmp/kokoro-voices.sha256; \
    sha256sum -c /tmp/kokoro-voices.sha256; \
    rm -f /tmp/kokoro.sha256 /tmp/kokoro-voices.sha256; \
    test -s "$tts_dir/models/kokoro-v1.0.onnx"; \
    test -s "$tts_dir/voices/voices-v1.0.bin"

# three.js for `Mode: 3d`; build.py only downloads it when this file is absent.
RUN set -eu; \
    mkdir -p /opt/video-explainer/home/.cache/video-explainer/vendor; \
    target=/opt/video-explainer/home/.cache/video-explainer/vendor/three.min.js; \
    curl -fsSL -o "$target" "https://cdn.jsdelivr.net/npm/three@${THREE_JS_VERSION}/build/three.min.js"; \
    printf '%s  %s\n' "${THREE_JS_SHA256}" "$target" > /tmp/three.sha256; \
    sha256sum -c /tmp/three.sha256; \
    rm -f /tmp/three.sha256; \
    test -s "$target"

# Fail the build, not the first render, when the browser cannot start.
RUN chrome="$(npx -y "hyperframes@${HYPERFRAMES_VERSION}" browser path)" && \
    test -x "$chrome" && \
    "$chrome" --version

# The base stage's tooling (corepack/pnpm) creates $HOME/.cache and $HOME/.npm as
# root. The seeding hook runs as node, so hand those cache roots over. Variant
# only: the standard image's content is unchanged. At runtime the volume mount
# usually hides them anyway, and the volume root is already writable by node.
USER root
RUN install -d -o node -g node -m 0775 \
      /home/node/.dsh/workspace/.cache \
      /home/node/.dsh/workspace/.npm
USER node

# Seeding hook: symlinks $HOME's plugin caches to the baked copies on start.
COPY --chmod=0755 scripts/dsh-variant-prepare.sh /usr/local/bin/dsh-variant-prepare

# Restore the runtime contract shared with the standard target.
# HYPERFRAMES_CACHE_DIR pins HyperFrames to the baked cache explicitly: its
# cache is refused when a lexical ancestor is group-writable, and $HOME is
# 0775 inside a volume. The /opt path has no such ancestor, so Chrome and the
# models resolve there regardless of how the workspace volume is mounted.
ENV HOME=/home/node/.dsh/workspace \
    DSH_HOME=/home/node/.dsh \
    PNPM_HOME=/home/node/.dsh/workspace/.local/share/pnpm \
    HYPERFRAMES_CACHE_DIR=/opt/video-explainer/home/.cache/hyperframes \
    VIDEO_EXPLAINER_VENV=/opt/video-explainer/venv

# ---------------------------------------------------------------------------
# video-explainer target: the toolchain above plus the packaged DSH CLI.
# ---------------------------------------------------------------------------
FROM video-explainer-tools AS video-explainer

COPY --from=build --chown=node:node /opt/dsh /app

# ---------------------------------------------------------------------------
# standard target: the default image, unchanged in content. Declared last on
# purpose (see the header comment).
# ---------------------------------------------------------------------------
FROM base AS standard

COPY --from=build --chown=node:node /opt/dsh /app
