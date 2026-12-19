# Gitflow: branches, pull requests and CI

This repository uses **trunk-based development**. `main` is always releasable;
work happens on short-lived branches merged into `main`; a release is an
immutable `vMAJOR.MINOR.PATCH[-prerelease]` tag on `main`. There are no release
or hotfix branches. See [versioning](versioning.md) for what a tag contains.

## Branches

| Branch | Branched from | Merged into | Purpose |
| --- | --- | --- | --- |
| `main` | — | — | The integration trunk. Protected, linear history, always releasable. |
| `feat/<slug>` | `main` | `main` (squash) | New capability or example. |
| `fix/<slug>` | `main` | `main` (squash) | Bug fix, including a fix after a release. |
| `docs/<slug>` | `main` | `main` (squash) | Documentation only. |
| `refactor/<slug>`, `chore/<slug>`, `test/<slug>` | `main` | `main` (squash) | Non-behavioral rework, maintenance, tests. |

Keep branches short-lived. Rebase on `main` rather than merging `main` into the
branch; the PR is squash-merged, so individual branch commits are never part of
`main` history. A released tag is never moved and a release is never stabilized
on a separate branch: fixes go to `main` and produce a new patch version.

## Pull requests

1. **One scoped change per PR.** Do not mix a release prep with unrelated work,
   and update the docs the change touches in the same PR.
2. **Conventional PR title.** The title becomes the squash commit message, so it
   is linted by the `pr-title` check: `feat(scope): ...`, `fix(scope): ...`,
   `docs(scope): ...`, `build: ...`, `ci: ...`, `refactor: ...`, `test: ...`,
   `chore: ...`. Breaking changes use `feat(scope)!: ...` or a
   `BREAKING CHANGE:` footer.
3. **CI must be green.** All applicable checks below must pass before merge.
4. **Squash merge only.** `main` stays linear and protected; merged PRs are one
   commit each.
5. **No direct pushes to `main`.** It is protected.
6. **Review for behavior changes.** Infrastructure, workflow, release and
   gateway-contract changes need a maintainer review; trivial docs changes still
   need the checks.

## Required checks

| Check | Workflow / job | Required on every PR? | What it verifies |
| --- | --- | --- | --- |
| `lint` | `ci.yaml` | yes | `scripts/check-versions.sh`, `scripts/check-examples.sh`, shellcheck, actionlint, yamllint, hadolint and documentation links. |
| `python` | `ci-python.yaml` | no (path-filtered) | Gateway ruff check/format and unit tests (`pytest` with coverage). |
| `manifests` | `ci-manifests.yaml` | no (path-filtered) | Manifest shape and a server-side dry-run against the agent-sandbox CRDs. |
| `pr-title` | `pr-title.yaml` | yes | Conventional Commit PR title. |
| `Analyze (python)`, `Analyze (actions)` | `codeql.yml` | yes (both jobs) | CodeQL static analysis for Python and GitHub Actions. |
| `dependency-review` | `ci.yaml` | yes | Dependency changes introduced by the PR. |

`python`, `manifests` and `build-amd64` use native `on.pull_request.paths`
filtering, so unrelated PRs skip them. The gateway image is built and published
by `build-gateway.yaml` on merge; `/healthz` is covered by the gateway unit
tests and its Dockerfile is linted by `lint`.

`ci-image.yaml` (`build-amd64`) validates the main image on a PR that changes
`Dockerfile`, `.dockerignore`, `versions.env` or the shared build-argument
script. It builds `linux/amd64` with the pins from `versions.env` — no registry
login and no push — and smoke-tests the result. It reads the trusted `main`
build cache but never writes one. A `versions.env`-only change that touches no
pin used by the image skips the build.

Because a skipped path-filtered check is not a passing check, require only the
always-on set: `lint`, `pr-title`, both CodeQL `Analyze` jobs and
`dependency-review`. Keep `python`, `manifests` and `build-amd64` as on-demand
checks that skip when unrelated to the change.

The publishing workflows (`_build-image.yaml`, `build-main.yaml`,
`build-gateway.yaml`) and `e2e-kind.yaml` are **not** required on every PR: image
builds run on trusted `main` pushes, and the kind end-to-end suite runs on a
weekly schedule plus manual dispatch because it is slow.

## Releases

Releases are cut directly from `main`:

1. Confirm `main` is green.
2. Open a release-prep PR: set the version with
   `make set-release RELEASE_VERSION=X.Y.Z` (this also updates the manifests),
   generate the new `CHANGELOG.md` section with git-cliff, and run `make check`.
   Do not create the tag yet.
3. Merge the release-prep PR. Wait for the `build-main.yaml` and
   `build-gateway.yaml` runs for that commit to succeed. They publish the
   commit images that a release promotes.
4. Create and push the annotated `vX.Y.Z` tag at the release-prep commit.
   `release.yaml` validates the tag and changelog, verifies both images for the
   commit, promotes their existing digests and creates the GitHub Release.
5. Fixes after a release are normal PRs to `main` followed by a new patch tag.

The release workflow does not build, test, edit the tree or open a follow-up PR.
The tag already contains the reviewed changelog. Full procedure:
[versioning](versioning.md).

## Fixes and rollback

A released tag is **never** moved or re-tagged. To fix a broken release:

1. Branch `fix/<slug>` from `main`, make the minimal fix with a test and merge
   through the normal PR checks.
2. Prepare and publish the next patch release with a new `vX.Y.Z` tag.

Rollback is also a re-release or a redeploy of an earlier digest, never a retag:
see [versioning](versioning.md#rollback).

## Tag protection

Release tags follow `vMAJOR.MINOR.PATCH`, with an optional prerelease suffix:

- only maintainers may create them;
- they cannot be deleted or force-updated;
- they are annotated and point at a commit on `main`, never at a release branch.

Image tags derive from the same release and are equally immutable. Historical
`dsh-v*` tags and images remain as record of the old scheme; they are not moved
or reused.

## One-time GitHub settings checklist

Configure these on the repository before relying on the workflow:

- [ ] **Branches → main**: require a pull request; require the always-on checks
      `lint`, `pr-title`, both CodeQL `Analyze` jobs and `dependency-review`
      (`python`, `manifests` and `build-amd64` are path-filtered and must not be
      required); require branches to be up to date; require conversation
      resolution; restrict direct pushes; allow only squash merges and enable
      "Automatically delete head branches".
- [ ] **Tags → `v*`**: restrict creation/update/deletion to maintainers; a tag push
      triggers the release workflow. Do not create release branches.
- [ ] **Actions → General**: allow GitHub Actions; set workflow permissions to
      read-only by default. The release workflow needs no PR-creation permission
      and pushes no branches.
- [ ] **Actions → Runners**: make the arm64 runners (`ubuntu-24.04-arm`) available
      to the public/private repository as appropriate.
- [ ] **Packages**: grant the release workflow `packages: write` (workflow
      permissions do this) and protect the
      `ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox` packages from deletion.
- [ ] **Security**: enable CodeQL default setup **or** keep the advanced
      `codeql.yml` workflow (not both), enable Dependabot alerts, Dependabot
      security updates and dependency review.
- [ ] **Secrets/Variables**: none are needed for image publishing; the workflows
      use `GITHUB_TOKEN`.
