#!/bin/sh
# Link the $HOME cache paths that the video-explainer plugin hard-codes to the
# copies baked into this image by the Dockerfile's video-explainer target.
#
# HOME is /home/node/.dsh/workspace, which is a volume in every supported
# deployment, so anything baked under it would be shadowed at runtime. The
# plugin (not this image) expands these paths itself and only honours
# VIDEO_EXPLAINER_VENV, so linking them in at container start is how the baked
# HyperFrames npx cache, Chrome/models cache and three.js cache get reused.
#
# HyperFrames itself is pointed at the baked cache with HYPERFRAMES_CACHE_DIR,
# not through the .cache/hyperframes link: it refuses a cache root whose
# ancestors are group-writable, which $HOME is inside a volume. The link is
# still created because the plugin's narrate.py reads the Kokoro files directly
# and takes a fast in-process path when they are there.
#
# Called by /usr/local/bin/dsh-entrypoint when present; safe to run by hand in a
# debug shell. It never overwrites an existing path and never fails startup: if
# a user already owns one of these paths the plugin simply falls back to
# downloading that asset (which needs egress).
set -u

baked_home=/opt/video-explainer/home
: "${HOME:=/home/node/.dsh/workspace}"

seed() {
  link="$HOME/$1"
  baked="$baked_home/$1"
  if [ -L "$link" ] || [ -e "$link" ]; then
    echo "video-explainer: keeping existing $link (baked copy at $baked not linked)" >&2
    return 0
  fi
  if [ ! -d "$baked" ]; then
    echo "video-explainer: baked cache missing, skipping $link" >&2
    return 0
  fi
  mkdir -p "$(dirname "$link")" 2>/dev/null || return 0
  if ! ln -s "$baked" "$link" 2>/dev/null; then
    echo "video-explainer: could not link $link to $baked" >&2
  fi
  return 0
}

# The plugin's hf_cmd() globs ~/.npm/_npx/*/node_modules/hyperframes.
seed .npm/_npx
# HyperFrames cache: the pinned headless Chrome, the Parakeet model and the
# Kokoro model/voices narrate.py reads directly.
seed .cache/hyperframes
# build.py's three.min.js cache for `Mode: 3d`.
seed .cache/video-explainer

exit 0
