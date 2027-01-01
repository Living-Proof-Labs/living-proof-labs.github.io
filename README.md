<!-- SPDX-License-Identifier: Apache-2.0 -->
# Living Proof Labs documentation root

**[Start here: documentation](https://docs.livingprooflabs.com/)**

This repository is the **publisher** of the organization documentation root. The
content (overview, vision, verification architecture, contribution page and the
manual/project directory) is authored in
[Living-Proof-Labs/.github `docs/`](https://github.com/Living-Proof-Labs/.github/tree/main/docs)
and declared in its `docs/site.json`. Edit content there, not here. This repository
owns the theme configuration, local search, navigation assembly, generated Task
reference, redirects, link checks, source identity and deployment. The publisher builds with the committed
[shared stylesheet](brand/docs/brand.css). See the [theme action and runnable
manual example](brand/docs/README.md) for how to stage it in a manual.
Search covers only the published root pages.

[content.lock.json](content.lock.json) records the reviewed protected
`.github` content commit and the SHA-256 of its documentation payload. The
publisher acquires those docs through the canonical GitHub API. The strict
settings audit is not an input to this pin, and this lock does not publish an
operational `.github` release. A later protected-main commit needs its own
reviewed lock. To prepare or refresh a release-backed pin (updating both
`content.lock.json` and `tests/fixtures/documentation-v1-manifest.json` while
preserving Renovate field order), run
`python3 tools/refresh_content_lock.py --target vX.Y.Z` (or
`task content:refresh -- --from-lock` on a Renovate PR, or `--latest` for the
newest immutable release), then run `task content`, `task content:pin` and
`task verify` in a fresh checkout. If a release declares pages not yet in
`APPROVED_PAGES` (`tools/docs_payload.py`), the tool leaves all files unchanged,
prints the page metadata and hashes for review, and exits with status `2` so
unreviewed pages remain rejected. `python3 tools/docs_source.py vX.Y.Z` remains
available for printing raw candidate review material. The publisher verifies
the immutable release and resolves its tag to the locked commit before rendering.
Renovate tracks `content.lock.json` in its own `documentation content` group
(`automerge: false`) so routine internal updates keep automerging; refreshing
`manifest_sha256` and the fixture still runs through this helper because
Mend-hosted Renovate does not run repository-defined `postUpgradeTasks` (#274).
Tag mode remains implemented for a lock that still names `repository`, `tag`,
and `commit`; it is not a fallback when documentation checks fail.
See [the docs-only source contract](docs/docs-only-support-draft.md).
`build.json` and every page record both the content and the
publisher revision. When that revision contains `docs/media/`, the build copies
the whole directory into the site's `media/` path, including `NOTICE.txt`,
without changing file bytes. A revision that has no `docs/media/` directory
still builds.

## Build and review

Host prerequisites: Docker, Git and Task 3.54.0. The published
`ghcr.io/living-proof-labs/browser-development:1.0.3` image supplies Python
3.12, uv 0.13.15, Task 3.54.0, Node 24 and Playwright Chromium; `task setup`
installs the locked Python packages from `uv.lock` (`zensical` 0.1.6 and
`playwright` 1.66.0).

```sh
task content    # fetch the pinned .github revision into .content (needs network)
docs_venv=$(mktemp -d)
docker run --rm --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv-cache -e UV_LINK_MODE=copy \
  -e UV_PROJECT_ENVIRONMENT=/tmp/docs-venv \
  -v "$PWD:/workspace" -v "$docs_venv:/tmp/docs-venv" -w /workspace \
  ghcr.io/living-proof-labs/browser-development:1.0.3 task setup
docker run --rm --network none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e XDG_CACHE_HOME=/tmp/xdg-cache -e XDG_CONFIG_HOME=/tmp/xdg-config \
  -e UV_PROJECT_ENVIRONMENT=/tmp/docs-venv \
  -v "$PWD:/workspace" -v "$docs_venv:/tmp/docs-venv:ro" -w /workspace \
  ghcr.io/living-proof-labs/browser-development:1.0.3 task verify
```

This host command is for Linux Docker hosts. The prepared development container
uses the same published image; inside it, use `task setup` then `task verify`
directly.
`task build`, `task check` and `task test` can be run separately. No nested Docker
is needed. To preview unmerged `.github` content, set `CONTENT_DIR` to that
checkout; the build records it as unpinned and CI refuses to publish it.
Dependency updates require a deliberate `uv lock` change and review.
The container's numeric user keeps generated output owned by the host contributor.

Serve `artifacts/site` over HTTP to inspect the artifact. Browser tests exercise
search result opening, preserved fragments/reload, keyboard/mobile controls and
palette persistence, and that the architecture page is reachable from the
homepage, the navigation, search and the `/architecture.html` redirect. Results are individual JUnit cases in
`artifacts/browser-tests.xml`; screenshots support review, not a full accessibility
certification. `task check` runs offline: every page declared in `build.json`
exists, local links, assets and fragments resolve, video sources, posters and
caption tracks resolve, published `media/` bytes match `build.json` when the
pin has `docs/media/`, redirects point to existing pages, architecture is in
navigation and the search index, and both revisions appear on every page.

## Diagrams

Fenced `mermaid` blocks in the published pages render as diagrams with the
vendored Mermaid 12.2.0 in [`docs/vendor/mermaid`](docs/vendor/mermaid/README.md),
loaded only on pages that have diagrams; nothing is fetched from a CDN. The
authoring guidance lives with the content, in `.github` `docs/contribute.md`.
`task check` fails if a block is left as code or a diagram page lacks the vendored
script; `task test` renders the architecture diagrams at desktop and phone widths in
light and dark, and saves `artifacts/mermaid-*.png`.

## Publication

Selected route: **Pages → Build and deployment → Source: GitHub Actions**.
Pages must already use GitHub Actions as its source before this merges; the branch
source has no page content any more.
The existing custom domain and DNS remain unchanged. `.github/workflows/docs.yml`
builds PR previews with `contents: read`; only the separate trusted-main deploy
job has `pages: write` and `id-token: write`. It checks freshness inside the
publication lock, verifies the publisher commit and that content is at the
locked, clean `.github` commit, and deploys the successful run's site.
The deploy job checks out the exact trusted publisher revision only to run its
artifact validator against its reviewed lock and `./.github/actions/deploy-pages`.
It never executes upstream content or code from the downloaded artifact.

Review artifacts expire after 14 days; the one-day Pages transfer artifact is
transport, not a public download promise. The live manual remains published.
Verify `build.json`, visible source identity, navigation, search and old links
against the successful deployment before calling a change delivered.

The shared read-only resolver supplies one `semver-version` and exact source
for pull requests and an explicit delivery retry; both run the same build,
checks and artifact seal. Main is release-first (collaboration-guidelines
`docs/releases.md`): an unversioned `verify` runs the same `task verify` on the
exact commit with the `development` label and seals nothing, and it gates
`release`. A main push resolves no separate forecast before `release`; the
shared release writer decides the version for that exact commit. Pull requests
and ordinary no-release main runs cannot publish. Only after it published `v<version>` at that commit does `build` build and seal the
site from the release's `version` and `commit` for `deploy`. If
main advances while the writer is checking the branch, the writer still tags
that sealed commit and does not update main. Main publication runs one at a
time, so the next run plans only after that tag exists. The shared rules treat
a fix and a maintenance commit, including a Renovate chore, as their own
release: that later run tags current main and deploys it. Pages then
independently requires the published stable tag, exact current main and the
sealed artifact from that attempt. A tag or version mismatch leaves the
current live site unchanged. A `GIT_CONFIG_COUNT` value that rewrites
`url.insteadOf` is outside this guard; using it would require control of the
runner environment. `RELEASES_ENABLED=false`
prevents a new release and therefore ordinary main deployment.

Publisher releases are distinct from the pinned `.github` content in
`content.lock.json`. If a Pages deployment fails after publication, re-running
only `deploy` is refused by the sealed-artifact attempt check (#136, closed as
not planned), and re-running all jobs on a `push` run skips `build` and
`deploy` because the release tag already exists. To recover delivery without
cutting a new release, run **Verify and publish documentation**
(`.github/workflows/docs.yml`) via `workflow_dispatch` on `main` with
`release_tag` set to the already-published exact current-main release tag
(for example `gh workflow run docs.yml --ref main -f release_tag=vX.Y.Z`); no
tag is created, and `post-deploy-check` verifies the live site. Use **Re-run
all jobs** only when retrying a `pull_request` or `workflow_dispatch` run
whose partial rerun retained an earlier attempt's version plan or artifact. No
old attempt's artifact is reused.

## Repository manuals and PR previews

Repositories publish their own manual under `docs.livingprooflabs.com/<repo>/`
through the shared pieces in `.github/`:

- `.github/actions/build-manual` builds and verifies a repository manual, in
  `preview` mode for pull requests and `release` mode for a release, inside
  the pinned `browser-development` container (so `uv` and `task` run in the
  container rather than remaining on the host runner). Caller environment
  variables stay excluded by default; pass whitespace-separated variable names
  via `forward-env` to opt specific values into `task manual:build` and
  `task manual:verify`. After each container step (and on stop), root-owned
  workspace entries are restored to the runner directory owner so follow-up
  host steps can write into `artifacts/manual/html/`.
- `.github/workflows/publish-pr-previews.yml` is the one reusable deployer for the
  preview feature, called from a thin caller workflow in each repository (it runs on
  `workflow_run` of that repository's pull-request manual workflow, and optionally
  of an overlay workflow).
- `.github/actions/publish-pr-previews` assembles a Pages site from a main manual
  plus previews; `.github/actions/resolve-latest-release` names the release to use.
- `.github/actions/upload-pages-artifact` resolves an attempt-scoped artifact
  name once, uploads via pinned `actions/upload-pages-artifact`, and exports
  both `artifact_id` and `artifact_name` for callers that upload in one job and
  deploy in another.
- `.github/actions/deploy-pages` deploys an uploaded Pages artifact through
  pinned `actions/deploy-pages`, defaulting `artifact_name` to
  `github-pages-${{ github.run_attempt }}` and retrying once after a 15 s
  settle when the initial attempt fails.

Rules the pieces enforce together:

1. **Main is always a release.** Main content is the manual built from the latest
   published release tag, at that tag's exact commit, with the release version and
   commit as its identity (`version.html` reads the release, never "candidate" or
   "development"). A pull-request run never builds, edits or redeploys main from its
   branch. With no published release the deployer publishes nothing.
2. **Previews are additive.** A preview is the `pr-preview-site` artifact of the
   successful `pull_request` run of the preview workflow for a same-repository PR's
   exact current head commit, extracted only under `pr/<number>/`. Fork PRs, stale
   heads, failed, expired or non-PR runs are skipped. Open PRs and artifacts are
   listed with full pagination; a listing that would be truncated fails the run.
   A closed PR has no preview in the next assembly, so it is dropped.
   Callers that produce extra preview files (such as verification reports) in a
   separate `workflow_dispatch` or `pull_request` workflow can pass
   `overlay-workflow` (plus optional `overlay-artifact`, default
   `pr-preview-reports`, and `overlay-subdir`, default `reports`). When a
   successful same-repository run of `overlay-workflow` exists for an open pull
   request's exact current head commit, its artifact (either raw files inside the
   artifact zip or a single `pr-preview.tar` entry with no extra entries) is
   extracted into `pr/<number>/<overlay-subdir>/`, replacing only that
   subdirectory while leaving the rest of the preview untouched. If no matching
   overlay run exists, or if downloading, validating, or extracting the overlay
   fails, the base preview stays unchanged. Callers that add a
   `workflow_dispatch` overlay workflow to `on.workflow_run.workflows` must also
   allow `github.event.workflow_run.event == 'workflow_dispatch'` in their job
   condition while keeping `head_repository.full_name == github.repository`.
   Callers can also opt in with `overlay-default-branch: 'true'` (default
   `'false'`, requiring `overlay-workflow` and
   `github.event.repository.default_branch`) to place the latest successful
   same-repository `workflow_dispatch` artifact from the default branch at the
   matching site-root path `<overlay-subdir>/` alongside the released manual
   (parity with `pr/<number>/<overlay-subdir>/`). The released manual stays
   untouched: `pr/`, `docs` (by itself; subdirectories such as `docs/reports`
   are allowed if absent from the release manual), `assets/`, top-level manual
   files, dotfiles, and any path already present in the released manual
   (case-insensitively) are never overwritten. When no unexpired default-branch
   artifact exists, or downloading, validating, or extracting it fails, the
   released manual and open PR previews still publish unchanged. Callers that
   link directly to `<overlay-subdir>/` can set `overlay-missing-message` to
   plain text (default `''`, up to 500 characters with no internal control
   characters or newlines; whitespace-only disables it; requires
   `overlay-workflow`) to render a short unavailable page with a relative link
   back to the manual whenever no matching overlay exists, without overwriting
   any existing path in the preview or released manual. Set
   `overlay-default-branch: 'true'` (and `overlay-missing-message`, when used)
   on both the preview workflow and the release deploy call to
   `publish-pr-previews`, or a release deploy will omit `<overlay-subdir>/`
   until the next preview refresh; triggering events must
   include `github.event.repository.default_branch` (for example, `schedule`
   events omit it).
3. **One deployer lock.** Every deployment of a repository's site runs inside the

   To enforce the 950 MB limit after overlays and pull request previews are
   added, set `size-guard-reporter-version` to a released
   `livingproof-reporter` that provides `enforce-site-size`. The action installs
   that version in an isolated environment. `max-site-size-mb` changes the limit,
   and `size-guard-compress-trial-data: 'true'` compresses an oversized site before
   pruning older report versions. Every pruned version is logged with the reason
   and sizes. If the newest and protected versions cannot fit, publishing stops
   before upload.
   concurrency group `repository-manual-pages` (cancel-in-progress is off) and
   assembles *main plus the current open previews* inside that lock. A release's own
   deploy job calls the same `publish-pr-previews` action on its release artifact, so a release
   keeps the open previews and a preview run keeps the release. Every deploy is a full
   reconstruction, so content is never lost. GitHub keeps only one pending job per
   concurrency group, though, so a newer preview run can cancel a pending release
   deploy run; that run then shows cancelled, and the next deploy republishes the
   same release.
4. **No branch deploys over main.** The deployer only runs on the default branch
   (`workflow_run` always does), and the `github-pages` environment must stay limited
   to `main`.
5. **Least token scope.** `contents: read`, `actions: read` (to read runs and
   artifacts), `pages: write` and `id-token: write` (deploy only). It never writes
   pull requests or comments.

The caller needs `actions: read` in its own `permissions` because a reusable workflow
cannot exceed its caller. Closing a PR is handled by running the pull-request manual
workflow on `closed` (its job skips) so `workflow_run` republishes without that
PR; no `pull_request_target` trigger is used. Pin the caller to a commit of this
repository; the shared workflow pins its own helper actions to a commit of this
repository too, so changing a helper means a follow-up bump of that pin.

`.github/actions/build-manual` retains each release Pages bundle for
`release-retention-days` (default `1`). When the deprecated `release-workflow`
input is set, `.github/actions/publish-pr-previews` waits up to
`release-bundle-wait-seconds` (default `120`) for an active release workflow run
on the release commit to upload its Pages bundle, and settles same-run readback
by `artifact-name` before returning. Callers whose `build-manual` runs outside
the `repository-manual-pages` lock can raise `release-bundle-wait-seconds` above
`120`; callers that run `build-manual` inside that lock (such as
`livingproof-sim-mujoco` and `livingproof-common`) must keep `build-manual`
outside the lock or leave the wait bounded to avoid stalling the lock. Both
`.github/actions/publish-pr-previews` (`artifact-name`) and
`.github/actions/deploy-pages` (`artifact_name`) default to
`github-pages-${{ github.run_attempt }}`, and `.github/actions/deploy-pages`
settles 15 s before retrying a failed `actions/deploy-pages` lookup once.
Callers overriding `artifact-name` pass the same attempt-scoped name (such as
`github-pages-${{ github.run_attempt }}`) via `artifact-name` to upload and
`artifact_name` to deploy, and avoid uploading a differently named Pages artifact
separately so readback settling covers the deployed artifact and reruns never
collide. When the release bundle is missing or expired,
`rebuild-missing-release-bundle` (default `'false'`) lets callers opt in to
rebuilding the manual from the exact `release-tag` (verified against
`release-commit`) with `verify-release-dir` before publishing. This fallback
runs inside the deploy job's permissions (with `persist-credentials: false`,
`enable-cache: false`, and no token passed to the rebuild step) and does not
provide `dist/` artifacts or custom environment variables, so enable it only for
repositories whose `task manual:build` and `task manual:verify` succeed from a
bare release tag checkout (not repositories such as `livingproof-reporter` that
require downloaded `dist/` archives, or ones expecting extra env vars such as
`MCP_PREVIEW_REPORT`). Callers can set
`allow-missing-release-bundle: 'true'` so missing or expired release bundles
leave GitHub Pages unchanged cleanly instead of failing. When enabled, `output-dir`
is not populated if `steps.<id>.outputs.published != 'true'`, so callers must gate
every downstream step (post-assembly scripts, custom `actions/upload-pages-artifact`
calls, and `.github/actions/deploy-pages`) on `steps.<id>.outputs.published == 'true'`.
`.github/workflows/publish-pr-previews.yml` already passes attempt-scoped
`artifact-name` / `artifact_name`, uses `.github/actions/deploy-pages`, and enables
`allow-missing-release-bundle`.

When a workflow builds and uploads a Pages artifact in a producer job and
deploys it in a separate downstream job, never recompute
`github-pages-${{ github.run_attempt }}` in the deploy job. On a deployment-only
rerun (`Re-run failed jobs`), GitHub Actions preserves the successful producer's
job outputs while incrementing `github.run_attempt` in the retried deploy job,
so recomputing the name there fails to find the attempt-1 upload. Instead, upload
with `.github/actions/upload-pages-artifact` in the producer job, export both
`artifact_id` and `artifact_name` as job outputs, gate the deploy job on both
non-empty outputs, and pass `artifact_name: ${{ needs.<producer>.outputs.<artifact-name> }}`
to `.github/actions/deploy-pages`:

- **Full rerun (`Re-run all jobs`):** the producer runs under the new
  `github.run_attempt`, uploads a distinct attempt-scoped archive, and exports
  the new name and ID to deploy.
- **Deployment-only rerun (`Re-run failed jobs`):** the skipped producer keeps
  its prior attempt's `artifact_name` and `artifact_id` outputs, and
  `.github/actions/deploy-pages` forwards that exact name to both its initial
  deploy step and its 15 s retry.

### Static asset passthrough

Repositories with pre-built or generated static files (such as assembled fixture
reports, HTML viewers, or images) can pass them through into `artifacts/manual/html/`
without a custom copy step in `Taskfile.yml` or raw HTML links:

- **Default directories (`static-dirs`):** `.github/actions/build-manual` defaults
  `static-dirs` to `'docs/reports docs/static'` and copies any matching
  repository-relative directories present after `task manual:build` (while reserving
  those prefixes in `MANUAL_STATIC_DIRS` even if `task manual:build` generates them
  during the build). `docs/static/` is always passed through automatically when present.
- **Custom or external directory (`static-dir`):** Pass `static-dir` (and optional
  `static-destination` relative to `artifacts/manual/html/`, defaulting to `static-dir`
  when relative inside the repository) to copy an arbitrary directory such as
  `${{ runner.temp }}/reports` into the built site before verification and packaging.
  Place static assets under a `docs/` subdirectory (such as `docs/static/` or
  `docs/reports/`) so relative links from `docs/*.md` match the built `docs/*.html`
  layout; assets at the site root are linked from `docs/*.md` using `../`. Symlinks,
  hard links, special files, path traversal, overlapping or case-colliding directories,
  overwriting existing manual files with differing bytes, and reserved destinations
  (`pr/`, `docs`, `assets/`, top-level manual pages, `build.json`, `search.json`,
  `sitemap.xml*`, `.nojekyll`) are refused.
- **Shared builder template:** [the repository-manual builder](templates/repository-manual/build.py)
  also reads `docs/static/`, optional `"static_dirs"` entries in
  `tools/manual/manual.json`, and `MANUAL_STATIC_DIRS` so relative Markdown links to
  non-Markdown assets inside those directories stay local manual links instead of
  rewriting to GitHub `blob/` URLs, and local `task manual:build` runs match CI output.
  Place Markdown-embedded images (`![...](...)`) in a repository-local static directory
  such as `docs/static/` so `build.py` can stage images into Zensical's build source
  before strict link/image validation; link external `static-dir` outputs copied after
  `task manual:build` using standard Markdown `[...](...)` links.

## Compatibility and rollback

Keep `/vision.html`, `/#published-manuals`, `/#livingproof`, and prior section anchors
working. `use_directory_urls: false` preserves HTML routes. The publisher
repository and its generated pages are [Apache-2.0](LICENSE).

A content rollback moves `content.lock.json` back to the last known-good `.github`
commit through review and rebuilds. A publisher rollback reverts the PR here.
The legacy Jekyll fallback (`_config.yml`, `_layouts/`, `assets/style.css`) was
removed: its page sources moved to `.github`, so it could no longer serve content.
If Actions publication is unavailable, redeploy the last successful run's
artifact; switching Pages back to branch publishing is no longer supported. This is a documented procedure,
not a claim that rollback was executed.

The [portal rollout issue](https://github.com/Living-Proof-Labs/.github/issues/3)
owns historical domain evidence. Neither this build nor a rollback changes DNS,
mail or the marketing site. The bounded navigation exception in AGENTS.md allows
current rendered-manual links while shared guidance stays pinned to v6.0.0.
