# The main DSH Web image

This repository's primary artifact is a container image that packages
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) Web
(`dsh web`) for Kubernetes and plain Docker. The [Dockerfile](../Dockerfile) at the
repository root builds it; every version pin it uses lives in
[versions.env](../versions.env).

The image is image-first: it is the product, and the examples under
[`examples/`](../examples/) are self-contained implementations that consume it.

## What the build does

The Dockerfile is a two-stage build. Both stages use the `node` images pinned by
digest in [versions.env](../versions.env): a mutable tag alone is not trusted, and
`./scripts/check-versions.sh` rejects an image reference without a `@sha256:` digest.

1. **Build stage** (`NODE_BUILD_IMAGE`) clones DSH at the pinned git ref, verifies
   that the clone's `HEAD` is exactly `DSH_COMMIT` (the build fails otherwise, so a
   moved upstream tag cannot silently change what the image packages), installs
   dependencies with pnpm, runs the production build, packages the `@deepseek-ai/dsh`
   CLI with `pnpm pack`, and installs its production dependencies with npm.
2. **Runtime stage** (`NODE_RUNTIME_IMAGE`) copies `/opt/dsh` to `/app`, adds the
   CLI tools DSH agents commonly use (`git`, `ripgrep`, `jq`, `yq`, `curl`, `wget`,
   `gh`, `tini`) plus `python3`/`python3-pip`/`python3-venv`, installs
   `bubblewrap` as DSH's preferred command-sandbox runner, and starts `dsh web`
   through a small entrypoint.

## Build it

```bash
make image          # canonical: builds the DSH Web image, no push
```

The Makefile targets use Docker when `docker info` succeeds, and fall back to
Podman when Docker is unavailable or unresponsive and `podman info` succeeds.
Select an engine explicitly with `make image CONTAINER_ENGINE=podman`. `make image`
reads [versions.env](../versions.env) and passes the pins as build args.
Pull requests that touch `Dockerfile`, `.dockerignore` or `versions.env` get the
same build for `linux/amd64` from the [`ci-image.yaml`](../.github/workflows/ci-image.yaml)
workflow — no registry login, no push — followed by a container smoke test.
To reproduce the equivalent by hand:

```bash
docker build \
  --build-arg DSH_VERSION=dsh-v0.3.0-rc.1 \
  --build-arg DSH_COMMIT=bb6cdc38265d7e445b9ae6e18ff025cc918a9b87 \
  --build-arg RELEASE_REVISION=r2 \
  --build-arg PNPM_VERSION=11.28.5 \
  --build-arg VCS_REF="$(git rev-parse --short HEAD)" \
  -t ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.3.0-rc.1-r2 .
```

### Build args

| Arg | Default / source | Purpose |
| --- | --- | --- |
| `DSH_REPO` | `https://github.com/deepseek-ai/deepseek-harness.git` | Upstream DSH repository to clone. |
| `DSH_VERSION` | `DSH_VERSION` in [versions.env](../versions.env) | Upstream DSH git tag/ref to package (the base tag, e.g. `dsh-v0.3.0-rc.1`), not the release identity. The Dockerfile records it as `io.sredevopsorg.dsh.version` and (for local builds) `org.opencontainers.image.version`; published builds set the version label to the full release identity. |
| `DSH_COMMIT` | `DSH_COMMIT` in [versions.env](../versions.env) | Full commit SHA `DSH_VERSION` must resolve to upstream. The build stage fails unless `git rev-parse HEAD` in the clone equals this value, which pins the source independently of a movable tag. |
| `RELEASE_REVISION` | `RELEASE_REVISION` in [versions.env](../versions.env) | Repository revision suffix (`rN`), recorded in `io.sredevopsorg.release.revision`. The release identity is `DSH_VERSION` plus `-RELEASE_REVISION` when set. See [versioning](versioning.md). |
| `PNPM_VERSION` | `PNPM_VERSION` in [versions.env](../versions.env) | pnpm version installed from npm with `npm install --global` in both stages. Node.js 25 and later ship no Corepack binary, so the pin is installed directly and records the same version DSH declares in `packageManager`. |
| `VCS_REF` | `git rev-parse --short HEAD` (via `make image`) | Source revision recorded for traceability. |
| `NODE_BUILD_IMAGE` | `docker.io/node:26-trixie@sha256:f7efbd697621b9f37c18767f5e02f116b2301818fb967b56ee7c049fa5d64be4` | Build-stage base image, pinned to the multi-arch index digest. |
| `NODE_RUNTIME_IMAGE` | `docker.io/node:26-trixie-slim@sha256:733cc443cf6497f7bbaa3e522c0367f36a806b53713eae68cbc28bfbc5e8849b` | Runtime-stage base image, pinned to the multi-arch index digest. |

Base images are pinned by digest because tags are mutable: `node:26-trixie` can be
re-pointed at a new build at any time. Bumping the tag and its digest is a
deliberate, reviewable change in [versions.env](../versions.env); environments that
mirror the image should also mirror the `node` digest they build from.

Never hard-code a version outside [versions.env](../versions.env):
`./scripts/check-versions.sh` (and `make check`) fails when a pin drifts.

## Runtime contract

### Entrypoint

The entrypoint is `tini -- /usr/local/bin/dsh-entrypoint`:

1. `tini` runs as PID 1 and reaps children/forwards signals.
2. The shell entrypoint applies defaults, derives a bind address when `DSH_HOST` is
   empty (the pod/container's first non-loopback IPv4), builds the
   `dsh web` command line, and `exec`s it so signals reach the Node process.
3. `localhost` and `127.0.0.1` are always added to DSH's trusted-host list; each
   `DSH_TRUSTED_HOSTS` entry is added as an extra `--trusted-host`.
4. When `DSH_PUBLIC_URL` is set but empty and both `DSH_PUBLIC_HOST` and
   `DSH_USER` are set, the entrypoint composes
   `<DSH_PUBLIC_SCHEME>://<DSH_PUBLIC_HOST>/u/<DSH_USER>/` and passes it as
   `--public-url`; it prints one `dsh-entrypoint: advertising …` line as a
   diagnostic. Unset `DSH_PUBLIC_URL` keeps the `http://localhost:<port>`
   development default, and an empty value without a host/user passes no flag,
   so DSH advertises its bind origin.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DSH_PORT` | `3080` | Port DSH Web listens on inside the container. |
| `DSH_HOST` | auto-detected non-loopback IPv4 | Bind address. Leave empty in Kubernetes so the pod IP is used automatically. |
| `DSH_PUBLIC_URL` | `http://localhost:${DSH_PORT}` when unset; the bind origin when set empty | Advertised HTTP(S) root: the launch URL printed in the logs, `DSH_WEB_URL`, the Web GUI URL in agent runtime context, and the address Settings → Remote connection shows and builds its private link, QR invitation and pairing URL from. Non-empty wins over everything. Set-but-empty means "compose, else let DSH advertise the bind origin". DSH never derives it from the request `Host`, so a deployment behind a proxy must supply it. |
| `DSH_PUBLIC_SCHEME` | `https` | Scheme used when the entrypoint composes the advertised URL (only when `DSH_PUBLIC_HOST` is set). Set `http` for a plain-HTTP exposure. |
| `DSH_PUBLIC_HOST` | empty | Host used when composing: `<scheme>://<host><path>` is advertised. Empty means no composition. |
| `DSH_USER` | empty | Path segment used when composing: `DSH_PUBLIC_URL=<scheme>://<host>/u/<DSH_USER>/`. Empty means no composition. The multi-tenant example projects the claim's `sandbox.users.io/dsh-user` label here, so each pod advertises its own gateway entry. |
| `DSH_TRUSTED_HOSTS` | empty | Extra `Host`/`Origin` allow-list entries, comma- or space-separated. `localhost`/`127.0.0.1` are always trusted. Required when a proxy forwards the browser's `Host`. |
| `DEEPSEEK_API_KEY` | empty | Provider credential read by DSH. Inject it with `-e`/`envFrom`; never bake it into the image. Only model calls fail when it is missing. |
| `DSH_HOME` | `/home/node/.dsh` | DSH state directory (conversations, sessions, config, credentials). The agent workspace is its `workspace/` subdirectory; mount one volume here. |
| `HOME` | `/home/node/.dsh/workspace` | OS home and process working directory: where `~` resolves, where tools keep caches and config, and where DSH's folder picker starts (it lists `$HOME` and has no start-path setting). See the workspace note below. |
| `DSH_PERMISSION_MODE` | `workspace-write` | Deployment default for DSH's file policy: `read-only`, `workspace-write`, or `danger-full-access` (which also turns approval prompts off). The confined modes need `bubblewrap` or Landlock inside the container; where neither is usable every bash command fails closed with `SANDBOX_UNAVAILABLE`. See the note below. |

The image also sets `NODE_ENV=production`, `HOME=/home/node/.dsh/workspace`,
`DSH_HOME=/home/node/.dsh`, and a `PATH` that includes `/app/node_modules/.bin`.

`HOME` decides where DSH's folder picker starts. DSH has no start-path setting:
the picker's browse backend lists `$HOME` when the dialog opens and labels that
listing *Home*. The image defaults `HOME` and `WORKDIR` to
`/home/node/.dsh/workspace`, inside the single `/home/node/.dsh` volume, so the
picker opens on the persisted agent workspace without a pod-level override. `~`
and every tool that keeps caches or config under `$HOME` (`npm`/`pnpm`, `uv` if
installed, `git`, `gh`, DSH's global `~/.agents` instructions and skills) follow,
so those dotfiles live in the workspace. DSH state (sessions, config and
credentials) stays at the `DSH_HOME` root; `.credentials.yaml` is not inside
`workspace/`, but the workspace is a subdirectory of `DSH_HOME`, so a shell that
can browse the parent can reach it. (The examples already run with
`DSH_PERMISSION_MODE=danger-full-access`, so this is not a new access boundary.)

The example sandbox templates
([minimal](../examples/minimal-single-tenant/manifests/10-sandboxtemplate.yaml),
[agents as a service](../examples/dsh-agents-as-a-service/manifests/base/10-sandboxtemplate.yaml))
mount the PVC at `/home/node/.dsh` and mount its `workspace` subPath again at
`/home/node/.dsh/workspace` (parent mount first). The second mount is not a
second volume: it makes the kubelet create and chown `workspace/` before the
container starts on a fresh PVC. Without it, the runtime would create the
missing cwd as root and the non-root `node` user could not write. An existing
sandbox created before this change keeps its stamped `HOME=/workspace` and old
`/workspace` mount until it is recreated; its PVC data at `workspace/` is
already in the new location, so recreating it does not move any files.

DSH confines bash commands itself (a second layer inside whatever container
sandbox you already run). Its Linux runners are `bubblewrap` and then Landlock,
and it fails closed rather than running unconfined. The image ships
`bubblewrap`, but Debian's binary is unsetuid: it needs **unprivileged user
namespaces** plus the namespace/mount syscalls. A hardened pod — non-root,
`capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault` — usually cannot
create one, and it may expose no Landlock runner either, in which case every
command fails with `SANDBOX_UNAVAILABLE`. Set
`DSH_PERMISSION_MODE=danger-full-access` only when the surrounding pod or VM is
the isolation boundary you rely on; keep the confined modes when the host
provides a working runner (check `grep -o landlock /sys/kernel/security/lsm` and
`bwrap --ro-bind / / true` inside the container first).

### Provider credentials

DSH resolves provider API keys from the environment when no stored credential
exists. The packaged provider catalog maps each provider to its standard
environment name. Commonly used names:

`DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`,
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`, `XAI_API_KEY`,
`MISTRAL_API_KEY`, `TOGETHER_API_KEY`, `CEREBRAS_API_KEY`,
`AI_GATEWAY_API_KEY`, `HF_TOKEN`.

Use `GEMINI_API_KEY` for Google Gemini (not `GOOGLE_API_KEY`), `HF_TOKEN` for
Hugging Face, and `AI_GATEWAY_API_KEY` for the Vercel AI Gateway. Inject keys
with `-e`/`--env-file` in Docker or a Secret + `envFrom` in Kubernetes; never
bake them into the image.

A key saved through DSH's credential store (`$DSH_HOME/.credentials.yaml`) wins
over the environment. The
[agents-as-a-service example](../examples/dsh-agents-as-a-service/docs/optional-hardening.md)
documents the optional `dsh-provider-keys-extra` Secret and the pod-refresh
procedure.

### Ports, volumes and signals

| Item | Value | Notes |
| --- | --- | --- |
| Exposed port | `3080/tcp` | `EXPOSE 3080`; one port serves the UI, assets, API, SSE and WebSocket traffic. |
| State + workspace volume | `/home/node/.dsh` | Declared with `VOLUME`; use a named volume (Docker) or PVC (Kubernetes). DSH state is at the root; the agent workspace is `workspace/`. |
| Working directory | `/home/node/.dsh/workspace` | The agent workspace and image `WORKDIR` (also `HOME`). The shipped templates mount the same PVC's `workspace` subPath here so a fresh PVC gets a writable directory. |
| Stop signal | `SIGTERM` | `tini` forwards it to `dsh web`; allow a graceful shutdown period. |
| User | `node`, UID/GID `1000` | The process is non-root. A PVC mounted at `DSH_HOME` must be writable by UID 1000. |

### Upgrading an existing deployment

Existing Kubernetes sandboxes keep their old pod spec until recreated: the old
`/workspace` was the same PVC's `workspace/` subPath, so recreating the sandbox
(the PVC survives) applies the new mount and `HOME` without moving data.

Docker needs one manual step because a pre-existing named volume is not
repopulated from the new image (a fresh volume is; Docker copies the image's
`/home/node/.dsh`, including `workspace/`):

```bash
# One-time: create the workspace with the image user's ownership.
docker run --rm -u 0 --entrypoint sh \
  -v dsh-home:/home/node/.dsh \
  ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.3.0-rc.1-r2 \
  -c 'mkdir -p /home/node/.dsh/workspace && chown 1000:1000 /home/node/.dsh/workspace'
```

For a bind mount, create the same directory on the host with UID/GID 1000
instead. Do not start the new image against an old volume until
`/home/node/.dsh/workspace` exists and is writable by UID 1000.

### Health probes

`/` is **not** a health endpoint: DSH returns `401` until a browser completes the
launch-token handshake. Probe `/favicon.svg` instead — it is unauthenticated and
served by the web layer, so it proves the HTTP server is up without triggering auth.

```yaml
startupProbe:
  httpGet: {path: /favicon.svg, port: 3080}
  periodSeconds: 5
  failureThreshold: 24
readinessProbe:
  httpGet: {path: /favicon.svg, port: 3080}
  periodSeconds: 5
livenessProbe:
  httpGet: {path: /favicon.svg, port: 3080}
  periodSeconds: 15
```

The shipped templates use the same path and startup budget; see
[`examples/minimal-single-tenant/manifests/10-sandboxtemplate.yaml`](../examples/minimal-single-tenant/manifests/10-sandboxtemplate.yaml).
A `startupProbe` is important because plugin activation (or the first start of a
large sandbox) can exceed a default liveness budget.

### Launch token

DSH prints its one-time launch URL to the logs:

```
dsh web: http://<host>:${DSH_PORT}/?token=...
```

Open that URL once to obtain DSH's auth cookie. After that the UI works at the bare
URL; without the cookie `/` answers `401` by design. The
[agents-as-a-service gateway](../examples/dsh-agents-as-a-service/gateway/) performs
this handshake server-side so browsers never see the token.

## Published image names and tags

Registry layout: the main image is the repository itself, and every example
component is a nested package below it:

```
ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox                        # main DSH Web image
ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox/dsh-agents-as-a-service/gateway   # example component
```

The main image is published multi-arch (`linux/amd64`, `linux/arm64`) to
GitHub Container Registry:

| Tag | Meaning |
| --- | --- |
| `dsh-v0.3.0-rc.1-r2` | Current release identity. **Immutable**: once published it never moves. |
| `main` | Development channel rebuilt when image-definition files change on `main`; not a release, not for production. |

Release identities, channels and rollback rules are defined in
[versioning](versioning.md). Tags are immutable, so production deployments should
pin a digest:

This is the only published image variant: a baked toolchain for the
video-explainer plugin was prototyped and rejected on size grounds, see
[ADR-1](adr/0001-no-video-explainer-image-variant.md).

```bash
docker buildx imagetools inspect ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.3.0-rc.1-r2
# ... pin the digest in your deployment manifests:
#   image: ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox@sha256:<digest>
```

## Verifying an image

```bash
docker inspect ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.3.0-rc.1-r2 \
  --format '{{json .Config.Labels}}'
# org.opencontainers.image.title / .version / .source
# io.sredevopsorg.dsh.version / io.sredevopsorg.release.revision
```

Release builds also publish SBOM and provenance attestations from the release
workflow (see [SECURITY.md](../SECURITY.md) and [gitflow](gitflow.md)).
