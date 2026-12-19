# Versioning, releases and changelog

[versions.env](../versions.env) is the **single source of truth** for the
upstream DSH pin, the repository release version, the pnpm version, the
control-plane versions and the image names. Build inputs have no copied defaults
in Dockerfiles or workflows.

`scripts/build-args.sh` maps versions.env to Docker build arguments;
`scripts/read-versions.sh` maps it to workflow values. The Makefile and image
workflows consume those scripts. `scripts/check-versions.sh` verifies the pins
that protect the artifact: SemVer, the full DSH commit, digest-pinned base
images and the deployable manifest references.

## Release version and tag

The repository has its own release version, independent of the upstream DSH
ref:

```
release tag = v + RELEASE_VERSION
image tag   = release tag
```

`RELEASE_VERSION` is `MAJOR.MINOR.PATCH`, optionally followed by a prerelease
suffix. SemVer build metadata (`+...`) is rejected because it is not a valid
container tag. The release tag is `vX.Y.Z`; the Docker tag is the same string.

`DSH_VERSION` and `DSH_COMMIT` are source provenance, not the release version.
Upgrading DSH does not change `RELEASE_VERSION`, and changing the release
version does not imply a DSH upgrade. Images record both:

- `org.opencontainers.image.version`: the release tag;
- `io.sredevopsorg.dsh.version`: the upstream DSH ref;
- `io.sredevopsorg.dsh.commit`: the upstream DSH commit;
- `org.opencontainers.image.revision`: the repository commit.

The current release version is in [versions.env](../versions.env). Historical
`dsh-v*` tags and images from the previous scheme remain valid history; this
tree starts the independent scheme at `0.4.0`.

## Why release identities are immutable

**Container tags are immutable** in this project: re-pushing a tag would silently
change what an existing deployment runs. A fix therefore publishes a new
version; a broken version is never re-tagged.

The tag is a normal annotated Git tag on `main`. There is no release branch.
The release-preparation commit contains the version bump, the updated manifest
image references and the new changelog section.

## Channels and commit images

| Channel | Image tag | Meaning |
| --- | --- | --- |
| Release | `vX.Y.Z` (from `RELEASE_VERSION`) | Immutable release. What production should pin, preferably by digest. |
| `main` | `main` | Development channel, moved by a trusted build from `main`. Never treat it as a release. |
| Build source | `sha-<full commit>` | Internal, immutable image for the exact commit. A release promotes this. |

The same channels exist for every published package, including the nested
example gateway. A release does not publish a floating `latest` tag.

## Build once, promote once

`build-main.yaml` and `build-gateway.yaml` run on trusted pushes to `main`.
They publish the mutable `main` tag and the commit tag `sha-<commit>`. The
commit tag stays addressable after `main` advances, so a release does not
depend on the `main` tag still pointing at its commit. A rerun checks that
commit tag first and does not replace an image that already exists.

`release.yaml` never builds an image. For a release tag it:

1. verifies that the tag is the SemVer tag for `RELEASE_VERSION` and that its
   commit is on `main`;
2. verifies the reviewed `CHANGELOG.md` section exists;
3. resolves both `sha-<commit>` images and checks their repository-commit and
   release-tag labels on both platforms; the main image must also carry the
   expected DSH version and DSH commit;
4. refuses to continue if a `vX.Y.Z` image tag already points at a different
   digest;
5. promotes the existing manifest lists under the release tags and verifies
   both platforms still resolve with the expected labels.

The promoted manifest list is copied as-is, so it carries the SBOM and
provenance attestations the main build produced. A missing image (build pending,
failed or cancelled) fails fast without writing a tag; rerun after the channel
build succeeds. A rerun is idempotent and repairs a partial publication because
an already-written tag resolves to the same digest.

The release workflow does not run tests: the protected PR checks on `main` are
the change gate, and the verified commit labels prove what the artifact is.

## Bumping pins

```bash
make set-dsh DSH_VERSION=dsh-vX.Y.Z   # update the upstream source pin only
make set-release RELEASE_VERSION=X.Y.Z  # update release version and manifests
make check
```

`set-dsh` resolves the new upstream tag to a full commit with `git ls-remote`,
rewrites only `DSH_VERSION` and `DSH_COMMIT` in versions.env, and leaves the
release version, manifests and docs alone. A DSH upgrade reaches a release when
that release is prepared.

`set-release` writes `RELEASE_VERSION` and updates the image references in the
manifests that must point at the new immutable tag. It does not tag, publish or
edit `CHANGELOG.md`. A release-prep commit must change `RELEASE_VERSION` in the
same commit as the changelog section: the new version makes the build workflows
publish the commit image whose version label the tag will be promoted from. A
changelog-only commit after the version bump has no image for its exact commit,
and `scripts/validate-release-tag.sh` rejects a tag on such a commit.

- New upstream DSH ref: use `make set-dsh`, then build/test it on `main` as a
  normal change; release it later under the next repository version.
- New repository release: use `make set-release`, generate the changelog, merge
  the release-prep PR, wait for the commit's images, then tag.
- Base images (Node and Python) are bumped by hand: change the tag **and** the
  `@sha256:` digest in versions.env, then run `make check`. The Dockerfiles take
  these values from the build arguments instead of carrying defaults.

`make set-version` and `RELEASE_REVISION` no longer exist. The old counter is
not needed because every repository release is a SemVer version.

## Release checklist

1. `main` is green and `make check`, `make test`, `make lint` pass locally.
2. Open the release-prep PR: run `make set-release RELEASE_VERSION=X.Y.Z` and
   regenerate the new changelog section with git-cliff (`make changelog` or
   `git-cliff --tag vX.Y.Z --output CHANGELOG.md`). Review both in the PR;
   `scripts/check-release-prep.sh` (run by `make check` and CI) verifies the
   section exists.
3. Merge it. Wait for the `build-main.yaml` and `build-gateway.yaml` runs for
   that exact commit to succeed.
4. Run `make release-dry-run` locally and review it.
5. Create and push the annotated `vX.Y.Z` tag at the release-prep commit (the
   commit that changed `RELEASE_VERSION`, not a later changelog commit), for
   example `git tag -a vX.Y.Z -m "release vX.Y.Z" <commit>` (or dispatch
   `release.yaml` with the existing tag). `scripts/validate-release-tag.sh`
   rejects a tag whose commit did not introduce the version. The workflow
   validates the tag and changelog, promotes both images, and creates the
   GitHub Release from the committed changelog section.
6. Verify with `docker buildx imagetools inspect` that both platforms resolve
   under the release tag and note the digest. Announce the tag and digest;
   deployments pin the digest.

No follow-up changelog PR is opened. If the image build is still running when
the tag is pushed, the release fails and can be re-dispatched after the build
finishes.

## Rollback

Tags and release images are **immutable**, so a bad release is never re-tagged
or deleted. Fix forward:

1. Merge the fix on `main` through a normal PR.
2. Prepare the next patch release and push its new `vX.Y.Z` tag.
3. Point deployments at the new digest; keep the broken tag for audit history.

Emergency rollback to the previous release is a redeploy of a **previous
digest**, not a re-tag.

## Changelog

`CHANGELOG.md` is generated by [git-cliff](https://git-cliff.org) from
Conventional Commits, configured in [cliff.toml](../cliff.toml):

```bash
make changelog   # regenerate CHANGELOG.md locally
```

- Do not edit `CHANGELOG.md` by hand. Generate and review its new section in the
  release-prep PR before the tag exists.
- The release workflow extracts the section for the tag and uses it as the
  GitHub Release body; it does not regenerate or edit the file.
- Commit messages and PR titles must be Conventional Commits so entries are
  grouped correctly.
- The changelog records historical versions on purpose and is excluded from
  version checks.

## Digest pinning

Supply-chain inputs are pinned to immutable content, not to mutable tags:

- **Build inputs**: every container base image is referenced by multi-arch index
  digest in versions.env, and the example gateway's Python dependencies are
  hash-pinned (`--require-hashes`).
- **Upstream source**: the Dockerfile clones `DSH_VERSION` and fails unless the
  clone's `HEAD` equals `DSH_COMMIT`, so a moved upstream tag cannot change what
  a rebuild packages.

Release identities are immutable in theory; deployments should still pin the
_resolved_ digest for reproducibility and supply-chain safety:

```bash
docker buildx imagetools inspect ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:vX.Y.Z
# then, in the deployment:
#   image: ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox@sha256:<digest>
```

The example manifests use the release tag so they stay readable and upgrade
with versions.env; production overlays should pin the digest. Release images
carry SBOM and provenance attestations (see [SECURITY.md](../SECURITY.md)).
