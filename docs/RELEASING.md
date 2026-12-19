# Releasing Alysis

This document is for maintainers publishing the Python package. Release
credentials are managed through protected GitHub environments; they must not be stored in the
repository or passed on the command line.

The commands below describe separately authorized releases from this repository. Do not run
tag or package publication as part of an ordinary source update. Verify the destination
repository before any push.

1. Start from a clean commit on `main` with all required checks passing.
2. Update the version in `pyproject.toml`, `src/alysis_code/__init__.py`, and `uv.lock`.
   Keep `MIN_RECOMMENDED_ALYSIS_CLI_VERSION` in
   `extensions/vscode-alysis/src/client/compatibility.ts` and the tested CLI
   version in `extensions/vscode-alysis/docs/architecture.md` in step. The
   extension compatibility test verifies these against `pyproject.toml`.
3. Move user-facing entries from `Unreleased` into a dated section in `docs/CHANGELOG.md`.
4. Run the release checks locally, including the focused [release checklist](release_checklist.md):

   ```bash
   uv sync --frozen --extra dev --extra documents --extra server --extra azure-host --extra shared-database --extra cloud-storage
   uv run --frozen --no-sync ruff check .
   uv run --frozen --no-sync ruff format --check .
   uv run --frozen --no-sync pytest -q
   ```

   The full suite imports the optional hosted-compute, database, and storage
   adapters. Install their declared extras for qualification even when external
   integration tests have no configured service and skip intentionally.

5. Run the extension compile, lint and unit checks from `extensions/vscode-alysis`:

   ```bash
   npm ci
   npm run compile
   npm run lint
   npm test
   ```

   Commit the release metadata and obtain review. From the clean candidate commit,
   generate its build identity and validate the exact release archives:

   ```bash
   uv run --frozen --no-sync python scripts/generate_build_info.py --require-clean --no-fetch
   ALYSIS_WHEEL_PLATFORM=portable uv build --clear --no-create-gitignore --no-build-isolation --no-sources --out-dir dist/python
   ALYSIS_WHEEL_PLATFORM=windows uv build --wheel --no-create-gitignore --no-build-isolation --no-sources --out-dir dist/python dist/python/*.tar.gz
   uv run --frozen --no-sync python scripts/release/validate_python_distributions.py dist/python \
     --expected-commit "$(git rev-parse HEAD)"
   ```

   A release is one sdist and two wheels built from it. The portable wheel
   (`py3-none-any`) leaves out the Windows-only package data: the sandbox helper, the
   Git signer and the bundled Git. The Windows wheel (`py3-none-win32.win_amd64.win_arm64`)
   carries them, and installers on Windows choose it because a platform tag outranks
   `any`. A build without `ALYSIS_WHEEL_PLATFORM` makes one `py3-none-any` wheel with
   everything, as before; the validator refuses that layout for a release.

   The generated `src/alysis_code/_build_info.py` is a build input, not a source change
   to commit. Restore its original contents after building; CI does this automatically.
6. Wait until CI has passed for the exact release commit, then create and push the
   version tag. When the release commit is the merge of a release pull request with
   exactly that pull request's files, the pull request's passing CI run counts, so the
   tag can go on as soon as the pull request is merged. Otherwise wait for the `ci.yml`
   push run on the release commit:

   ```bash
   VERSION=0.14.0
   git tag "v${VERSION}"
   git push origin "v${VERSION}"
   ```

The public tag-triggered `release` workflow validates that the tag, package version,
source commit, and default branch agree. Before building, it finds the newest `ci.yml`
push run for that exact commit on the default branch and requires a successful run
and all required jobs, including both shards of all three Python suites. Missing,
running or failed CI stops publication; it never falls back to an older successful run.

While that push run has no result yet (missing or still running), the release
pull request's CI can stand in for it. It counts only when GitHub records one merged
pull request from this repository whose merge is the release commit, the release
commit's tree is the pull request head's tree (trees are compared, not commits), the
default branch had nothing that the head did not already contain (so the pull
request's CI tested the same files), and the newest `ci.yml` run for that head
succeeded with every required job. A finished push run for the release commit always
decides, so a failed one is never overridden. In every other case the push-run rule
above applies. Manual publication recovery supplies an explicit CI run ID, either the
push run or the release pull request's run, subject to the same checks.

The release reuses that full-suite result instead of running the suite again. It
still performs three-platform reliability qualification, builds and validates the
actual source distribution and wheel, creates an SBOM and provenance attestations,
and publishes through PyPI trusted publishing. The release receipt records the
verified CI run ID and the commit that run tested. Internal workflows remain manual-only.

After publication:

- confirm the GitHub Actions run completed successfully;
- verify the version and files on PyPI;
- install the wheel in a clean environment; and
- run `alysis-code --version` and `alysis-code --help`.

The distribution validator installs the exact wheel and its declared runtime dependencies
in a fresh virtual environment, without development extras or inherited Python paths.
It checks help, version, simulated hosted login, and an ordinary first agent turn with
a local model-response fixture. No real account or paid model call is needed.

Never move or reuse a published version tag. If a release is defective, fix the problem and publish
a new patch version. Yank a PyPI release only when leaving it available would harm users.

## Unsigned native build checks

`managed-cli-build-check` builds and smoke-tests the native executable on all six
supported platforms. It runs only when dispatched by hand, while the VS Code extension
that bundles this executable is not being released. Windows ARM64 and Intel macOS can reuse a tested static OpenSSL
installation in this unsigned workflow. Signing workflows continue building OpenSSL
from source and do not consume this cache.

The cache key binds the platform, runner environment and image version, installation path,
build script and cache validator. Changes to the source pin, configure flags or test
recipe therefore invalidate it. An exact hit must also match a receipt containing
the identity and SHA-256 of every installed file. This receipt detects stale or
damaged contents; it is not signed provenance. Cache access follows
[GitHub's branch and PR scope rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#restrictions-for-accessing-a-cache).

On team-owned runners, set `RUNNER_ENVIRONMENT=self-hosted`, the matching
`RUNNER_OS`/`RUNNER_ARCH`, `RUNNER_TEMP`, and `ALYSIS_RUNNER_IMAGE_ID` in the runner
environment before using the cache helper. The image ID must identify the actual
OS, compiler and SDK build; change it whenever any of those change. An unversioned
self-hosted runner cannot reuse this cache. Hosted and self-hosted identities never
share an entry. This support does not change workflow runner labels or enable
automatic internal runs.

On a miss, partial match or invalid receipt, the installation is cleared and the full
source build and upstream tests run. Only a successful job saves a new cache. Every
run still installs the frozen application dependencies, checks the linked OpenSSL
version and SBOM, builds the application, and smoke-tests its actual executable.

For a fresh qualification, manually dispatch `managed-cli-build-check` with
`rebuild_openssl` enabled; this bypasses both cache reads and writes. If an immutable
cache entry is damaged, delete that specific entry in Actions caches so the next
successful build can replace it. Runner image or build-input changes require
one new cold build before later runs benefit.

## PyPI

Release tags build the wheel and source distribution. The publish job expects PyPI trusted
publishing to be configured for this repository and release workflow.

After the workflow finishes:

- Confirm the package page shows the expected version.
- Install the package in a clean environment.
- Run `alysis --help`.

## Failed releases

- Do not rerun publication from a different commit under the same tag.
- Do not bypass a failing validation, scan, signature, or provenance check.
- Keep failed workflow logs and artifacts private if they contain operational details.
- Correct the source, increment the version when necessary, and create a new reviewed tag.
