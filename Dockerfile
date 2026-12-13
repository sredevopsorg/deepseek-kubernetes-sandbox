# syntax=docker/dockerfile:1.7
#
# The primary artifact of this repository: DeepSeek Harness Web (dsh web),
# packaged as a slim, non-root, multi-arch runtime image.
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
ARG NODE_BUILD_IMAGE=docker.io/node:26-trixie@sha256:dbb2466ce9312874d6fb2e7424c0b85a11ba3da17d1c322d0760c78c47d031ff
ARG NODE_RUNTIME_IMAGE=docker.io/node:26-trixie-slim@sha256:d1bc497dd8ceb2b022365a924f667bca16d1cfe64079911ede70f426a8346818

# ---------------------------------------------------------------------------
# Build stage: clone DSH at the pinned ref, build, and package the CLI.
# ---------------------------------------------------------------------------
FROM $NODE_BUILD_IMAGE AS build

ARG DSH_REPO=https://github.com/deepseek-ai/deepseek-harness.git
ARG DSH_VERSION=dsh-v0.3.0-rc.1
ARG DSH_COMMIT=bb6cdc38265d7e445b9ae6e18ff025cc918a9b87
ARG PNPM_VERSION=11.28.5

ENV CI=true \
    NODE_OPTIONS=--max-old-space-size=4096

# Node.js 25 and later ship no Corepack binary, so pnpm is installed from npm
# with the pinned version instead. The version matches DSH's packageManager
# field, so pnpm never switches itself at install time.
RUN npm install --global --no-audit --no-fund "pnpm@$PNPM_VERSION" \
 && pnpm --version

WORKDIR /src

# Clone the pinned ref and fail closed unless it resolves to DSH_COMMIT. A moved
# tag would otherwise silently change what the image packages.
RUN git clone --single-branch --branch "$DSH_VERSION" --depth 1 "$DSH_REPO" . \
 && actual="$(git -C /src rev-parse HEAD)" \
 && if [ "$actual" != "$DSH_COMMIT" ]; then \
      echo "error: $DSH_REPO $DSH_VERSION resolved to $actual, expected DSH_COMMIT $DSH_COMMIT" >&2; \
      echo "error: update DSH_VERSION/DSH_COMMIT in versions.env with scripts/set-version.sh" >&2; \
      exit 1; \
    fi

RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    pnpm install --frozen-lockfile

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
RUN --mount=type=cache,target=/root/.npm \
    cd /opt/dsh \
    && npm install --omit=dev --no-audit --no-fund \
    && test -f lib/bin.js \
    && node lib/bin.js web --help >/dev/null

# ---------------------------------------------------------------------------
# Runtime stage
# ---------------------------------------------------------------------------
FROM $NODE_RUNTIME_IMAGE AS runtime

ARG DSH_VERSION=dsh-v0.3.0-rc.1
ARG RELEASE_REVISION=r2
ARG PNPM_VERSION=11.28.5
ARG VCS_REF=unknown

LABEL org.opencontainers.image.title="DeepSeek Harness Web packaged by SREDevOps.org" \
      org.opencontainers.image.description="DeepSeek Harness Web (dsh web) as a slim, non-root, Kubernetes-ready image" \
      org.opencontainers.image.source="https://github.com/sredevopsorg/deepseek-kubernetes-sandbox" \
      org.opencontainers.image.version="$DSH_VERSION" \
      org.opencontainers.image.revision="$VCS_REF" \
      org.opencontainers.image.licenses="MIT" \
      io.sredevopsorg.dsh.version="$DSH_VERSION" \
      io.sredevopsorg.release.revision="$RELEASE_REVISION"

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
    && rm -rf /var/lib/apt/lists/*

RUN install -d -o node -g node -m 0775 "$HOME" "$DSH_HOME"

RUN npm install --global --no-audit --no-fund "pnpm@$PNPM_VERSION" && \
    pnpm --version

COPY --from=build --chown=node:node /opt/dsh /app

COPY <<'EOF' /usr/local/bin/dsh-entrypoint
#!/bin/sh
set -eu
: "${HOME:=/home/node/.dsh/workspace}"
: "${DSH_HOME:=/home/node/.dsh}"
: "${DSH_PORT:=3080}"
: "${DSH_HOST:=}"
: "${DSH_TRUSTED_HOSTS:=}"
: "${DSH_PUBLIC_SCHEME:=https}"
: "${DSH_PUBLIC_HOST:=}"
: "${DSH_USER:=}"

# Advertised URL. DSH prints it, exports DSH_WEB_URL from it, and builds the
# Remote-connection private link, QR invitation and pairing URL from it; it
# never derives it from the request Host. Precedence:
#
#   1. DSH_PUBLIC_URL, when set to a non-empty value: explicit wins.
#   2. DSH_PUBLIC_URL set but empty, plus DSH_PUBLIC_HOST and DSH_USER: the
#      per-user gateway entry, <scheme>://<host>/u/<user>/. The multi-tenant
#      SandboxTemplate supplies the user from the claim label and the exposure
#      overlay supplies the host, so a pod behind the gateway advertises a URL
#      a browser can reach instead of its own pod IP.
#   3. Unset: the local-development default below.
#   4. Set but empty with no host/user: no flag, so DSH advertises the bind
#      origin (port-forward and single-tenant use).
DSH_COMPOSED_URL=""
if [ -z "${DSH_PUBLIC_URL+set}" ]; then
  DSH_PUBLIC_URL="http://localhost:${DSH_PORT}"
elif [ -z "$DSH_PUBLIC_URL" ] && [ -n "$DSH_PUBLIC_HOST" ] && [ -n "$DSH_USER" ]; then
  DSH_COMPOSED_URL=1
  DSH_PUBLIC_URL="${DSH_PUBLIC_SCHEME}://${DSH_PUBLIC_HOST%/}/u/${DSH_USER}/"
fi

# DSH rejects wildcard hosts. Pick the container/pod's first non-loopback IPv4.
if [ -z "$DSH_HOST" ]; then
  DSH_HOST="$(node -e 'const os=require("os"); const ifaces=Object.values(os.networkInterfaces()).flat(); const addr=ifaces.find(v=>v&&v.family==="IPv4"&&!v.internal); if(!addr){process.exit(1)} process.stdout.write(addr.address)')"
fi

if [ -n "$DSH_PUBLIC_URL" ]; then
  # Announce the composed entry (a diagnostic: the token-bearing line is DSH's).
  [ -z "$DSH_COMPOSED_URL" ] || echo "dsh-entrypoint: advertising ${DSH_PUBLIC_URL}"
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
