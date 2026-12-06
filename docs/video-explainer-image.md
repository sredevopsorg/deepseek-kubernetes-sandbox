# The video-explainer image variant

The [main image](main-image.md) stays small: DSH Web plus the usual developer
CLI. Some agent workflows need much more than that. The **video-explainer**
variant is the same image with the tools that
[`@sredevopsorg/dsh-video-explainer`](https://github.com/sredevopsorg/dsh-plugins/tree/main/plugins/video-explainer)
needs to turn a topic, article, codebase or URL into a ~1-minute explainer video
without downloading anything on first use.

Both images come from the [Dockerfile](../Dockerfile) at the repository root:
`standard` (the default target, unchanged in content) and `video-explainer`.
They share the `build` and `base` stages, so one commit compiles DSH once.

**Platform:** `linux/amd64` only. HyperFrames renders the browser from
`chrome-for-testing`, which publishes no linux/arm64 headless shell; the arm64
source needs its own browser and toolchain pins. The build fails closed for any
other architecture rather than publishing an image whose first render cannot
work.

**Size:** about 1.7 GB as published (CI reports the exact figure for every
build), well under 1 GB for the standard image. Headless Chrome and the two
speech models dominate.

## Published tags

The variant is a tag on the main package, not a new package:

| Tag | Contents | Meaning |
| --- | --- | --- |
| `dsh-v0.2.2-rc.5-video-explainer` | DSH Web + video toolchain, port `3080` | Immutable release identity for the variant. |
| `latest-video-explainer` | Same | Most recent variant release. |
| `main-video-explainer` | Same | Development channel, rebuilt when the image definition changes on `main`. |

```bash
docker pull ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.2.2-rc.5-video-explainer
```

Pin a digest in production, exactly as for the main image:

```bash
docker buildx imagetools inspect ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.2.2-rc.5-video-explainer
# image: ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox@sha256:<digest>
```

## What the variant adds

Everything below is baked into the image, pinned in
[versions.env](../versions.env) and verified by `./scripts/check-versions.sh`:

| Component | Why | Notes |
| --- | --- | --- |
| `ffmpeg` + `ffprobe` | Mix audio, encode the MP4, probe renders for QA | Debian trixie's build, includes `libx264` |
| Python 3.12 venv at `/opt/video-explainer/venv` | The plugin's pipeline scripts | `numpy`, `kokoro-onnx`, `soundfile`; created with `uv`, which also provisions the interpreter |
| `uv` | The plugin's documented way to extend the venv | Pinned release tarball, SHA-256 verified |
| HyperFrames @ the plugin's pinned version | The renderer | Installed into the npx cache the plugin's `hf_cmd` fast path uses |
| HyperFrames' pinned headless Chrome | Deterministic HTML→MP4 rendering | ~390 MB; verified to launch during the image build |
| Chrome runtime libraries + fonts | A headless shell needs `libnss3` and friends, and captions need fonts | Debian set from HyperFrames' own `linuxDeps` list |
| Kokoro voiceover model + voices | The skill's default `Voice: kokoro:af_heart` | Same files and SHA-256s HyperFrames pins |
| Parakeet alignment model | Word-synced captions and sound cues | Installed with `hyperframes models install parakeet` |
| `three.js` r149 | `Mode: 3d` | Build.py's cache path |
| `espeak-ng` | Non-English Kokoro phonemes (`es`, `fr`, `hi`, `it`, `pt-br`, `ja`, `zh`) | |

Not included on purpose:

- **Blender** — sculpted/fractured meshes are optional; the 3D mode uses
  procedural Three.js meshes.
- **`yt-dlp`** — optional web-clip sourcing; add it yourself if you want
  `clip:` scenes.
- **The plugin itself.** DSH profiles and plugins are user state inside
  `DSH_HOME`, which is a volume, so an image cannot preseed them. Install the
  plugin once in your profile:

  ```bash
  dsh plugin --profile web add "github:sredevopsorg/dsh-plugins#7319349195be7ad4cc19fb5fcf7e989ed88273cb&path:/plugins/video-explainer"
  ```

  The image's prerequisites were derived from that commit; a plugin bump that
  changes `skills/video-explainer/scripts/setup.sh` or `requirements*.txt` needs
  a matching rebuild.

## Why the caches live outside `$HOME`

`HOME` is `/home/node/.dsh/workspace`, inside the `DSH_HOME` volume. Anything
baked there would be hidden at runtime, so the baked assets live in
`/opt/video-explainer/` and the image points its tools at them:

| Asset | How it is found at runtime |
| --- | --- |
| Headless Chrome, Kokoro model, Parakeet model | `HYPERFRAMES_CACHE_DIR=/opt/video-explainer/home/.cache/hyperframes` |
| Python pipeline venv | `VIDEO_EXPLAINER_VENV=/opt/video-explainer/venv` |
| HyperFrames binary (`npx` cache) | `$HOME/.npm/_npx` symlinked to `/opt/video-explainer/home/.npm/_npx` |
| `three.min.js` for `Mode: 3d` | `$HOME/.cache/video-explainer` symlinked to `/opt/video-explainer/home/.cache/video-explainer` |
| Kokoro file reads in `narrate.py` | `$HOME/.cache/hyperframes` symlinked to the HyperFrames cache root |

`HYPERFRAMES_CACHE_DIR` is set explicitly rather than relying on the symlink:
HyperFrames refuses a cache whose lexical ancestors are group-writable, and
`$HOME` is `0775` inside a volume (`/home/node/.dsh/workspace` in the image,
typically group-writable on a PVC). The `/opt` path has no such ancestor, so
Chrome and the models resolve regardless of how the workspace is mounted. The
`$HOME/.cache/hyperframes` symlink is still created for the plugin's own direct
file reads — `narrate.py` reads the Kokoro model in-process when that path
exists and otherwise falls back to the HyperFrames CLI, which is slower but
equally offline.

`/usr/local/bin/dsh-variant-prepare` creates the three symlinks at container
start (the entrypoint runs it when present; it is safe to run by hand). It only
creates a link when the destination does not exist yet, never overwrites
existing data, and never blocks startup. If a user already owns one of those
paths, that asset comes from the plugin's slow path instead, which needs egress.
Renders, transcode caches and locks are written under `/opt/video-explainer`,
keeping them out of the DSH volume.

`VIDEO_EXPLAINER_VENV=/opt/video-explainer/venv` is set in the image, so the
plugin's `scripts/py` launcher uses the baked venv. GPU, Docker, cloud render
and Gemini voice APIs are not configured; the variant is the local, CPU-only
path.

## Build it

```bash
make image-video-explainer   # linux/amd64 target, bakes Chrome and the models
make run-video-explainer     # build and run it (adds --shm-size=1g)
```

The build downloads roughly 1.4 GB (Chrome, Parakeet, Kokoro, CPython, wheels). Layer caching keeps
that to a one-time cost per pin bump: the variant's layers sit below the
packaged DSH `/app` layer, so a DSH version bump does not redownload them, and
CI reads the standard image's cache scope for the shared `build`/`base` layers.
`RUN --mount=type=cache` is used for the pnpm store and npm cache, which needs
BuildKit (Docker 23+; recent Podman) — the same requirement as the existing
heredoc `COPY` in the main image.

By hand:

```bash
docker build --target video-explainer \
  --build-arg HYPERFRAMES_VERSION=0.9.79 \
  --build-arg UV_VERSION=0.13.13 \
  -t dsh-web-video-explainer:dev .
```

## Run it in Kubernetes

The variant is a drop-in replacement for the image in the
[agents-as-a-service example](../examples/dsh-agents-as-a-service/README.md),
but a video render is not a web request:

- **Resources.** Give the pod at least 2 CPU / 4 Gi (a 1080p30 render of ~60 s
  uses several cores and hundreds of MB per Chrome renderer). The example's
  default `1` CPU / `1Gi` limit is too small.
- **`/dev/shm`.** Chrome needs more than the 64 MB default. Mount a memory
  `emptyDir` at `/dev/shm` (or use `--shm-size=1g` with `docker run`).
- **Writable `/opt/video-explainer`.** Renders write locks, transcode caches and
  temporary frames there. It is owned by the `node` user (uid 1000), so the
  normal non-root security context works; do not make it read-only.
- **No egress needed.** A render, narration and QA run offline once the plugin
  is installed. Web media (`media.py`) and Gemini voice do need network.
- **gVisor is untested.** Chrome may fail under `runsc`; the variant is
  validated on the default runtime only. If you enable gVisor, test a render
  before trusting it.
- **HyperFrames telemetry.** The renderer reports anonymous usage by default
  (no file paths or composition content). Disable it in the image or at
  runtime with `hyperframes telemetry disable`, or by setting
  `HYPERFRAMES_NO_TELEMETRY=1`.

## Verifying an image

```bash
docker run --rm --network none --entrypoint sh <image> -c '
  /usr/local/bin/dsh-variant-prepare
  ffmpeg -version | head -n1
  "$VIDEO_EXPLAINER_VENV/bin/python" -c "import numpy, kokoro_onnx, soundfile"
  ls "$HOME/.npm/_npx"/*/node_modules/.bin/hyperframes
  "$(ls "$HOME"/.npm/_npx/*/node_modules/.bin/hyperframes | head -n1)" doctor --json
'
```

The image records `io.sredevopsorg.image.variant=video-explainer` plus the
HyperFrames version and the plugin commit its prerequisites came from:

```bash
docker inspect -f '{{ json .Config.Labels }}' <image> | jq .
```

CI does the same with `--network none` in `ci-image.yaml`, including an FFmpeg
encode and a real Chrome render, so a missing library or an unlinked cache fails
the pull request instead of the first render.
