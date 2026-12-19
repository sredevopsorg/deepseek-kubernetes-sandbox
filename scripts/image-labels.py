#!/usr/bin/env python3
"""Read a published image's config labels without pulling it.

The release workflow uses this to prove that a tag really was built from the
commit and release version it is about to be published as. It talks to the
registry HTTP API (manifest -> config blob), so it needs no container runtime
and downloads a few kilobytes instead of the whole image.

    scripts/image-labels.py ghcr.io/owner/repo:tag                      # all labels
    scripts/image-labels.py ghcr.io/owner/repo:tag --label KEY          # one value
    scripts/image-labels.py ghcr.io/owner/repo:tag --digest             # index digest
    scripts/image-labels.py ghcr.io/owner/repo:tag --digest --missing-ok

Public packages need no credentials. To read a private package, set
GITHUB_TOKEN or GHCR_TOKEN plus GHCR_USERNAME (GitHub Actions provides the
actor as GITHUB_ACTOR). The token is exchanged for a scoped registry token
with Basic authentication; a GitHub token is not a registry bearer token.

Exit status is 0 on success and 1 when the reference cannot be resolved. With
--missing-ok a missing tag exits 0 with no output, while network and auth
errors still exit 1, so callers can distinguish "absent" from "unknown".
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ACCEPT = ", ".join(INDEX_TYPES + MANIFEST_TYPES)


class NotFound(Exception):
    """The reference does not exist in the registry."""


def die(message: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"image-labels: {message}", file=sys.stderr)
    raise SystemExit(1)


def split_reference(reference: str) -> tuple[str, str, str]:
    """Split 'registry/repo[:tag][@digest]' into (registry, repository, ref)."""
    if "/" not in reference:
        die(f"expected <registry>/<repository>[:tag], got {reference!r}")
    registry, rest = reference.split("/", 1)
    ref = "latest"
    if "@" in rest:
        rest, ref = rest.split("@", 1)
    elif ":" in rest.rsplit("/", 1)[-1]:
        rest, ref = rest.rsplit(":", 1)
    return registry, rest, ref


def request(
    url: str,
    token: str | None,
    accept: str | None = None,
    missing_ok: bool = False,
    authorization: str | None = None,
) -> tuple[bytes, dict]:
    headers = {}
    if authorization:
        headers["Authorization"] = authorization
    elif token:
        headers["Authorization"] = f"Bearer {token}"
    if accept:
        headers["Accept"] = accept
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as response:
            return response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        if missing_ok and error.code == 404:
            raise NotFound(url.split("?")[0]) from error
        die(f"{url.split('?')[0]} -> HTTP {error.code} {error.reason}")
    except urllib.error.URLError as error:
        die(f"{url.split('?')[0]} -> {error.reason}")


def pull_token(registry: str, repository: str) -> str | None:
    configured = os.environ.get("GITHUB_TOKEN") or os.environ.get("GHCR_TOKEN")
    url = (
        f"https://{registry}/token?scope="
        f"{urllib.parse.quote(f'repository:{repository}:pull', safe=':/')}"
        f"&service={urllib.parse.quote(registry)}"
    )
    authorization = None
    if configured:
        username = os.environ.get("GHCR_USERNAME") or os.environ.get("GITHUB_ACTOR")
        if not username:
            die("set GHCR_USERNAME (or GITHUB_ACTOR) with GITHUB_TOKEN/GHCR_TOKEN")
        credentials = base64.b64encode(f"{username}:{configured}".encode()).decode()
        authorization = f"Basic {credentials}"
    payload, _ = request(url, None, authorization=authorization)
    try:
        return json.loads(payload).get("token")
    except json.JSONDecodeError:
        die(f"could not parse a registry token from {registry}")


def resolve(reference: str, platform: str, missing_ok: bool = False) -> tuple[str, dict]:
    """Return (index digest, image config) for the platform image behind a tag."""
    registry, repository, ref = split_reference(reference)
    token = pull_token(registry, repository)
    base = f"https://{registry}/v2/{repository}"

    payload, headers = request(f"{base}/manifests/{ref}", token, ACCEPT, missing_ok)
    digest = headers.get("Docker-Content-Digest") or headers.get("docker-content-digest")
    if not digest:
        die(f"{reference}: registry returned no manifest digest")
    manifest = json.loads(payload)

    if "manifests" in manifest:
        operating_system, _, architecture = platform.partition("/")
        matches = [
            entry
            for entry in manifest["manifests"]
            if entry.get("platform", {}).get("architecture") == architecture
            and entry.get("platform", {}).get("os") == (operating_system or "linux")
            and entry.get("platform", {}).get("os.version") is None
            and entry.get("artifactType") is None
        ]
        if not matches:
            die(f"{reference}: no {platform} image in the manifest list")
        payload, _ = request(f"{base}/manifests/{matches[0]['digest']}", token, ACCEPT)
        manifest = json.loads(payload)

    config_digest = manifest.get("config", {}).get("digest")
    if not config_digest:
        die(f"{reference}: manifest has no image config")
    payload, _ = request(f"{base}/blobs/{config_digest}", token)
    return digest, json.loads(payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reference", help="<registry>/<repository>[:tag][@digest]")
    parser.add_argument("--platform", default="linux/amd64", help="platform to read labels from")
    parser.add_argument("--label", help="print only this label's value")
    parser.add_argument("--digest", action="store_true", help="print only the manifest digest")
    parser.add_argument(
        "--missing-ok",
        action="store_true",
        help="exit 0 with no output when the reference does not exist (other errors still fail)",
    )
    args = parser.parse_args()

    try:
        digest, config = resolve(args.reference, args.platform, args.missing_ok)
    except NotFound:
        return
    if args.digest:
        print(digest)
        return

    labels = {key: value for key, value in (config.get("config", {}).get("Labels") or {}).items()}
    if args.label:
        if args.label not in labels:
            die(f"{args.reference}: label {args.label} is not set")
        print(labels[args.label])
        return

    print(json.dumps(labels, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
