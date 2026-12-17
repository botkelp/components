# Component freshness and upgrade verification

This repository includes an automated, evidence-based freshness audit. It replaces the October draft in PR #47 with a fresh implementation: the branch `feat/component-freshness-audit` is left untouched.

## How it works

`scripts/check_freshness.py`:

1. Discovers every directory under `components/` that contains a `manifest.json`.
2. For each component:
   - Parses `sources` of type `github-releases` that carry a release tag URL and compares the declared tag with upstream GitHub Releases. Monorepo packages (`@scope/name@version`) are matched against the newest stable release for that package. Repos that publish tags without Releases fall back to tags. Untagged `releases` pages and reference-only repos are listed under `skipped_sources`, not treated as pins.
   - Extracts package pins from `json_merge` actions and `templates/package.json.ejs`, and checks the latest stable version on the npm registry.
   - Extracts exact pins from `requirements*.txt.ejs` and checks PyPI.
   - Extracts runtime pins: `Dockerfile.ejs` `FROM` images (all stages), compose images, and CI Python matrices, then checks their support window on endoflife.date.
3. Compares pinned versions with upstream and classifies each component as:
   - **current**: every lookup succeeded and nothing is outdated or end-of-life;
   - **outdated**: every lookup succeeded, but at least one pin is behind upstream or a runtime cycle is end-of-life;
   - **error**: at least one upstream lookup failed (for example a dead source URL or a 404 package);
   - **unverified**: nothing auditable was found (for example Docker-only components with no version pins).
4. Writes `reports/freshness.json` with per-check evidence (source URL, method, timestamp, latest version, comparison) and `reports/SUMMARY.md`.

## Rules enforced

- A failed lookup is never counted as audited coverage. A failed lookup is never reported as current.
- A component is current only when every audited lookup succeeded and none is outdated.
- Runtime pins, including `gcp-hosting`'s Dockerfile, are audited like package pins.
- Reports are generated per run into `reports/`, which is gitignored. No sample report is committed; the workflow uploads the generated report as an artifact.
- Upgrades are suggestions only. Nothing is merged or overwritten automatically.

## Running locally

```bash
pip install packaging
python scripts/check_freshness.py
python tests/test_freshness.py
```

Set `GITHUB_TOKEN` to avoid anonymous GitHub API rate limits. Set `FRESHNESS_REPORT_DIR` to write reports somewhere other than `reports/`.

The script exits non-zero when any component has a failed lookup, so CI surfaces dead source URLs instead of hiding them. Outdated components do not fail the run; they appear in the report.

## CI

`.github/workflows/freshness.yml` runs:

- Weekly (Monday 06:00 UTC) and on demand (`workflow_dispatch`);
- On pull requests that touch manifests, the checker, or the workflow.

The checker step runs with `GITHUB_TOKEN` (read-only `contents: read`) and is not wrapped in `continue-on-error`. The report is uploaded from `reports/` only after the run; it never reads a committed sample. The job summary shows counts and failed lookups.

## Compatibility

Framework compatibility ranges remain in each `manifest.json` `compatibility` object and in `catalog.json` (checked by `check_catalog_sync.py`). An upgrade that would violate those ranges must be evaluated separately before any pin change is accepted; this audit only reports freshness.
