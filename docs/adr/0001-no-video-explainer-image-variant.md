# ADR-1: No dedicated video-explainer image variant

- **Status:** rejected — the prototype was discarded before merge.
- **Date:** 2026-12-06.
- **Decision:** the repository keeps publishing exactly one image (the
  `standard` target of the root [Dockerfile](../../Dockerfile)). It does not
  ship a second image with the
  [video-explainer](https://github.com/sredevopsorg/dsh-plugins/tree/main/plugins/video-explainer)
  toolchain baked in. A sandbox that wants to render explainer videos installs
  the plugin's prerequisites itself (the plugin's `setup.sh` prints the exact
  commands) in a sandbox that has egress, or derives a private image.
- **Why:** a working prototype measured **1.74 GB** as a published image,
  against a standard image well under 1 GB. The image is pulled per node and
  inherited by every sandbox in a warm pool, so that growth is paid everywhere
  even though video rendering is a rare, opt-in workload. The size was not
  incidental to the implementation — it is the toolchain:
  - headless Chrome (HyperFrames renders through its own pinned build, ~390 MB
    on download, and it must be pinned per architecture for reproducible frames),
  - the Kokoro voiceover model (325 MB) and voice bank (28 MB),
  - the Parakeet word-alignment model (~590 MB on download),
  - an isolated Python venv (numpy plus `onnxruntime` for Kokoro),
  - FFmpeg, `espeak-ng`, Chrome's Debian runtime libraries and caption fonts.

  Dropping the optional voice stack (the plugin's default, but not required for
  silent or Gemini-voiced videos) removes roughly two-thirds of that, yet still
  leaves a browser-plus-encoder image that is several times the size of the
  standard one — and a single versioned artifact cannot be half-baked.
- **Cost:** a video render now downloads ~1.4 GB once per sandbox and needs
  egress at that moment; the offline first-render guarantee is lost. In return
  the repository keeps one artifact, one multi-arch build matrix (the variant
  was amd64-only, because `chrome-for-testing` publishes no linux/arm64 headless
  shell), one set of published tags, and no coupling to a foreign plugin's
  renderer, model or browser pins.

## What the prototype proved (and what is worth keeping)

The rejected branch is gone; these findings are the part worth recording.

- **Structure works.** One `Dockerfile` can expose `standard` (default, last
  stage) and a heavier target that shares `build`/`base`, with the heavy layers
  in a stage that does not depend on the DSH compile — so a DSH bump does not
  re-download Chrome or models. `_build-image.yaml` needed `target`, `platforms`
  and a per-build `key` (distinct digest artifacts and cache scope for two
  builds of the same package in one run).
- **Offline rendering is achievable.** With the toolchain baked, a one-second
  H.264 render completes with `--network none`, and a CI smoke test can gate on
  FFmpeg encoding, venv imports, the models' SHA-256s, and a real HyperFrames
  render.
- **Volume shadowing needs explicit pointers.** `HOME` is
  `/home/node/.dsh/workspace`, inside the `DSH_HOME` volume, so baked caches
  must live outside it and be referenced explicitly: HyperFrames refused a cache
  root whose lexical ancestors are group-writable (which `$HOME` is inside a
  volume), so `HYPERFRAMES_CACHE_DIR` had to point at the baked path rather than
  rely on a symlink into `$HOME`; the plugin's own hard-coded `$HOME` reads
  (npx cache, `three.min.js`, Kokoro files) still needed seeding at container
  start.
- **Operational prerequisites** that a future attempt must document: ≥2 CPU /
  4 Gi, a ≥1 Gi `/dev/shm` (Chrome needs more than the 64 MB default), a
  writable cache directory owned by uid 1000, and gVisor untested.

## Revisit when

- The dominant components shrink (for example a quantized TTS model, a smaller
  alignment model, or a browser story that is both pinned and cheap), **and**
- the repository has a concrete image-size budget for an optional variant, or
- video rendering becomes a default workflow rather than an opt-in one, or
- the toolchain can be delivered as a runtime cache layer
  (OCI artifact / init container / warm-pool volume) instead of image layers.
