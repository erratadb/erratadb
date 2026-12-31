# ErrataDB Specification

**ErrataDB** (`https://erratadb.org`) is an independent, execution-verified public registry of scientific correctness bugs in research software.

## Core Principles

1. **Maintainer response is informational, never a gatekeeper.** Any reproducible defect backed by a self-contained minimal reproducible example (MRE) and concrete workflow breakage proof is published publicly alongside its Severity rating and a copy-pasteable local workaround or suggested upstream fix, even when an upstream tracker is locked, unmaintained, or a maintainer characterizes the behavior as an intended design trade-off.
2. **Proof-carrying, agent-ready submissions.** Increasingly, software defects are uncovered by researchers using AI-assisted audits alongside manual review. ErrataDB channels that work cleanly: submitters and agents must supply deterministic executable proof (`repro.R` / `repro.py`) AND concrete `breakage_scenarios` showing how real analyses fail, verified in a network-disabled container before publication.
3. **Clear Severity + Honest Boundaries + Scientific Domains.** Major silent defects are called out plainly (`Critical`, `High`, `Moderate`, `Low`). Every entry carries a canonical `EDB-<YYYY>-<NNNN>` permalink on `https://erratadb.org/entry/<ID>`, a first-class `domain` (`bioinformatics`, `statistics`, `scientific-computing`, `machine-learning`, `geosciences`, `physics`, `other`) powering domain-scoped views such as `https://bio.erratadb.org`, and an `evidence_level`:
   - `literature_audited` (displayed as **Published-Cohort Audited**): reproduced on raw-count datasets from published studies alongside the synthetic MRE.
   - `real_cohort_verified` (**Real-Cohort Verified**): verified on real empirical cohort data in addition to the synthetic MRE.
   - `synthetic_mre` (**Synthetic MRE**): verified via a self-contained inline synthetic fixture.
   Every entry also documents `unaffected_regimes` (explicit negative-control boundaries where pipelines are confirmed unaffected).
4. **Upstream Reporting & Maintainer Feeds.** Verified defects may be reported upstream to package trackers or maintainers with minimal reproducible examples, and every package and domain also gets static Atom/RSS and JSON feeds (`/feeds/packages/<slug>.{xml,json}` and `/feeds/domains/<domain>.{xml,json}`). Maintainers can opt in to active notifications in `subscriptions/packages.yaml` (`webhook` adapter live via `scripts/notify_subscribers.py`; `github_issue` and `email_digest` adapters planned), and can submit Right-of-Reply updates to `maintainer_status`. If a maintainer does not subscribe or does not reply, the verified erratum stays publicly visible for every working lab and AI coding agent to check.
5. **Low Fixed Hosting Cost.** Git-backed source of truth on GitHub, Astro static site + lightweight Cloudflare Worker (serving static catalogs, Markdown advisories, dataset slices, and feeds directly from CDN Static Assets), free public GitHub Actions Docker `--network=none` sandbox execution, zero-cost deterministic static triage, and low-cost Gemini verification audits only after sandbox execution succeeds.

## Constitutional Verification Boundary & ID Namespaces

> **Constitutional Rule:** *If a `--network=none` container cannot deterministically prove it, ErrataDB does not publish it.*

- **`EDB-YYYY-NNNN` (V1 Active):** Execution-verified scientific correctness bugs in research software (R, Python, Bioconductor, CRAN, PyPI, CLI).
- **`EDE-YYYY-NNNN` (V1 Active):** Execution-verified public dataset and portal errata (`datasets/<YYYY>/EDE-<YYYY>-<NNNN>/`: portal comparator mappings, sex-label mismatches, channel polarity inversions, mechanical file defects) re-verified offline inside `--network=none` Docker from bounded SHA-256-pinned primary-file slices (`slice.json <= 64 KiB`).
- **`PC-YYYY-NNNN` (V1 Active):** Paper Checks linking published studies to verified `EDB-*` software advisories (`safe`, `patched`, or `affected`), queryable by DOI and BibTeX via `erratadb check-refs <file.bib>`, MCP `erratadb_check_dois`, and `GET /api/v1/papers?doi=...`.
- **`EPE-YYYY-NNNN` (V2 Reserved):** Reserved namespace for future **Executable Computational & Formal Paper Errata** provable inside a `--network=none` container (deposited code/supplement SHA-256 mismatch against published tables, ML train/test leakage, p-value miscalculation, or Lean 4 / SymPy formal counterexamples, with zero commentary on author intent).
- **Permanent Exclusions:** Wet-lab image forensics / misconduct allegations (Western blot or microscopy duplication) and subjective peer-review critiques are permanently excluded.

## 4-Level Severity Rubric

| Severity | Value | Software Definition | Dataset Definition |
|---|---|---|---|
| **Critical** | `critical` | Silently distorts scientific conclusions, effect sizes, rankings, or p-value/FDR calibration under default or standard usage in a widely used package. | Cohort-wide or comparator-level defect that silently invalidates primary comparisons or statistical models (such as a cancer cell line labelled as healthy tissue, arm-wide sex-label inversions, or duplicated sample columns). |
| **High** | `high` | Silently corrupts outputs under specific realistic parameter combinations, cohort sizes, or common wrapper workflows without raising an error. | Substantial subset, modality, or preprocessing defect affecting a meaningful fraction of samples or slides, or requiring raw-slot recovery (such as 10% discordant sex labels, an inverted imaging channel on 3 of 9 slides, or doubly log-transformed matrices with intact raw counts). |
| **Moderate** | `moderate` | Produces anomalous values, misordered tables, misleading diagnostics, or partial drops that routine QC checks can detect. | Bounded, detectable mechanical file defect affecting a small subset of features or fields (such as Excel date-mangled gene symbols in a deposited count matrix). |
| **Low** | `low` | Crashes, hangs, or raises an explicit runtime error. Disrupts pipelines, but cannot silently corrupt published results. | Structural or formatting error that fails parsers loudly rather than silently corrupting downstream numbers. |

## Verification Pipeline

1. **Stage 1: Deterministic Intake, Anti-Mock & Static Safety Scan (`agents/static_scan.py`, `erratadb validate`, optional `agents/triage_agent.py`):**
   - Validates `entry.yaml` against `schema/entry.schema.json`.
   - Scans `repro.*` and `patch.*` to block network calls, shell escapes, subprocess execution, mocking/monkey-patching (`unittest.mock`, `monkeypatch`, `assignInNamespace`, `unlockBinding`, `testthat::with_mocked_bindings`, `mockery::`), and filesystem writes outside `/tmp/work`.
   - Enforces a deterministic target-import honesty check confirming `repro.*` actually loads/imports `target.package`.
   - Validates `env.yaml` language parity, strict `<= 6` package cap, and exact binary-only version pinning.
   - Checks `dist/index.json` / `dist/cli-index.json` for duplicates on `(package, component, failure_mode)`.
   - Optionally runs low-cost Gemini triage (`gemini-3.5-flash-lite`) for semantic duplicate and completeness checks.
2. **Stage 2-3: Two-Stage Isolated Sandbox Execution (`runner/execute_mre.py` / `erratadb verify`):**
   - **Prep stage (network enabled to official registries only):** Installs up to 6 strictly pinned packages from `env.yaml` into a cached read-only library/venv volume using prebuilt binaries (Posit Public Package Manager / BioCcontainers for R/Bioconductor with exact version verification, `uv --only-binary=:all:` wheels for Python).
   - **Exec stage (`--network=none --read-only --cap-drop=ALL --pids-limit=128 --memory=4g --cpus=2`):** Mounts the entry and library read-only with ephemeral `/tmp/work`, enforces a 120s timeout with container cleanup and a 2 MiB per-stream host capture cap, parses `/tmp/work/result.json` (or delimited stdout JSON), rejects trivial no-op fake MREs where `expected_value == actual_value` (except `low`-severity captured crashes), verifies the workaround in the same environment, hashes all inputs with SHA-256, and writes `verification.json`.
   - Clean PRs passing Stage 1 run automatically on free public GitHub Actions `ubuntu-latest` (unless emergency kill-switch `vars.ERRATADB_REQUIRE_MANUAL_SANDBOX_LABEL=true` is enabled).
3. **Stage 4: Dual Technical-Honesty & Defamation/Policy Firewall (`agents/auditor_agent.py`):**
   - Runs only after Stage 2-3 succeeds (`reproduced: true`, `exit_code: 0`, `timed_out: false`, `target_package_verified: true`), using `gemini-4-hydrogen` (configurable) with Interactions API structured JSON output.
   - Evaluates BOTH technical honesty (`technical_honest`, `verdict`: `verified|disputed|rejected`, `confidence`: `0.0-1.0`) and objective editorial/defamation policy (`policy_safe`, `policy_flags`: zero personal attacks, zero accusations of maintainer motive/negligence/fraud, zero wet-lab image forensics).
   - Computes deterministic `auto_publish_eligible = reproduced && exit_code == 0 && !timed_out && target_package_verified && workaround_tested && discrepancy_resolved && technical_honest && policy_safe && verdict == "verified" && confidence >= 0.90`.
   - When `auto_publish_eligible == true`, `promote-verification.yml` Ed25519-signs `verification.json`, commits the receipt, and enables `gh pr merge --auto --squash` if `vars.ERRATADB_AUTO_MERGE=true`. When `policy_safe == false`, `confidence < 0.90`, or `verdict != "verified"`, it posts crisp actionable feedback and applies `needs-review` (never auto-merging).
4. **Acceptance & Publication:**
   - Once merged to `main`, `.github/workflows/build-index.yml` rebuilds `dist/index.json`, `dist/cli-index.json`, static agent artifacts (`/llms.txt`, `/llms-full.txt`, `/openapi.json`, `/.well-known/erratadb.json`, `/sitemap.xml`, `/entries/<id>.md`, `/api/v1/entries*.json`, `/api/v1/domains/<domain>.json`, `/api/v1/packages/<slug>.json`, `/api/v1/papers.json`, `/api/v1/notices.json`, `/api/v1/patches.json`, `/api/v1/comments.json`, `/api/v1/feed.json`, `/patches/<entry_id>/<patch_id>.<ext>`, `/api/v1/schemas/*.json`), global updates feeds (`/feeds/updates.{xml,json}`), and per-package + per-domain Atom/RSS + JSON feeds, then deploys the Astro site to Cloudflare Workers Static Assets when `CLOUDFLARE_API_TOKEN` is configured. Opted-in webhook subscribers can be notified explicitly via `scripts/notify_subscribers.py --send`.

## Agent & Developer Interfaces

| Interface | Entrypoints / Endpoints | Notes |
|---|---|---|
| **Static Agent Read Layer** | `/llms.txt`, `/llms-full.txt`, `/skill.md`, `/openapi.json`, `/.well-known/erratadb.json`, `/robots.txt`, `/sitemap.xml`, `/entries/<id>.md`, `/datasets/<id>.md`, `/datasets/<id>.slice.json`, `/api/v1/entries.json`, `/api/v1/entries/<id>.json`, `/api/v1/datasets.json`, `/api/v1/datasets/<id>.json`, `/api/v1/lint-rules.json`, `/verifiers/verify_dataset.py`, `/verifiers/erratadb_lint.R`, `/api/v1/domains/<domain>.json`, `/api/v1/packages/<slug>.json`, `/api/v1/papers.json`, `/api/v1/notices.json`, `/api/v1/patches.json`, `/api/v1/comments.json`, `/api/v1/feed.json`, `/patches/<id>/<patch>.patch`, `/feeds/updates.{xml,json}`, `/badges/<id>-<status>.svg`, `/api/v1/schemas/{entry,verification,submit,dataset-erratum,dataset-verification,paper-check,external-notice,patch,comment,update,version-matrix}.schema.json`, `/cli-index.json` | Pre-rendered into `dist/` by `scripts/build_index.py` (using static `schema/openapi.json` template); served as static CDN assets. |
| **Dynamic Worker API** | `GET /api/health`, `GET /api/v1/search`, `POST /api/v1/check`, `POST /api/v1/validate`, `GET/POST /api/v1/datasets`, `POST /api/v1/datasets/validate`, `GET/POST /api/v1/papers`, `GET /api/v1/notices`, `POST /api/v1/papers/validate`, `POST /api/v1/papers/scan`, `GET /api/v1/patches`, `POST /api/v1/patches/validate`, `GET /api/v1/comments`, `POST /api/v1/comments/validate`, `GET /api/v1/feed`, `POST /api/submit` (alias `/api/v1/submit`); `POST /api/v1/patches` and `POST /api/v1/comments` are maintainer-Bearer-only (public disabled with HTTP 403) | CORS-enabled JSON endpoints with `domain`, `package`, `accession`, `portal`, `kind`, `doi`, `notice_type`, and feed `type` filters, streaming caps (64 KiB / 128 KiB for code scan), and structured field-level error hints. |
| **Unified Python CLI** | `erratadb check` (lockfiles + code linter + dataset accessions), `check-refs <file.bib>`, `search`, `show`, `init`, `validate`, `verify`, `submit`, `datasets` (`list`, `show`, `lint`, `scaffold`, `validate`, `submit`), `papers` (`list`, `mark`, `scan`), `patches` (`list`, `show`, `submit`), `feed`, `mcp` (plus `erratadb-check`) | Standalone package in `cli/` (`pyyaml`, `jsonschema[format-nongpl]`, `packaging`, `numpy`) with bundled schemas, dataset pre-flight lint rules and R wrapper (`/verifiers/erratadb_lint.R`), dataset accession checking, BibTeX/DOI citation checking, raw `git apply` patch streaming, chronological feed reader, code/notebook scanning, share links, and README badges; works offline in a repo checkout or standalone via `pip`. |
| **Stdio MCP Server** | `erratadb-mcp` (JSON-RPC 2.0 over stdio, zero external MCP framework dependencies) | Exposes 19 tools (`erratadb_search`, `erratadb_get_entry`, `erratadb_check_environment`, `erratadb_check_dois`, `erratadb_scaffold_submission`, `erratadb_validate_submission`, `erratadb_submit_submission`, `erratadb_list_paper_checks`, `erratadb_mark_paper`, `erratadb_scan_paper_code`, `erratadb_list_patches`, `erratadb_get_feed`, `erratadb_list_datasets`, `erratadb_get_dataset`, `erratadb_check_accessions`, `erratadb_scaffold_dataset`, `erratadb_validate_dataset`, `erratadb_submit_dataset`, `erratadb_lint_dataset`) and 8 resource patterns (`erratadb://llms.txt`, `erratadb://entries`, `erratadb://entry/<id>`, `erratadb://datasets`, `erratadb://dataset/<id>`, `erratadb://papers`, `erratadb://patches`, `erratadb://feed`). |

## Parallel Patches, Comments & Chronological News Feed

ErrataDB hosts downloadable community and upstream patches alongside verified advisories (`entries/<YYYY>/<EDB-ID>/patches/PATCH-*.{yaml,patch,R,py}`, validated by `schema/patch.schema.json` and exported statically to `/api/v1/patches.json` and `/patches/<EDB-ID>/<PATCH-ID>.<ext>`):

- **Patch provenance & URL separation:** Every patch declares `kind` (`unified_diff`, `runtime_hotfix`, or `fork_branch`), `target_versions`, `apply_command`, SHA-256 integrity digest, and an honest `verification_status` (`pending`, `patch_attached`, `sandbox_verified`, or `upstream_merged`). True upstream references use `upstream_pr_url` or `upstream_commit_url` (e.g. Bioconductor git commits), while external/personal staging forks are explicitly separated into `staging_pr_url`.
- **Direct piping & validation:** All `unified_diff` patches are single-diff `git apply`-compatible files. `erratadb patches show <EDB-ID> --raw` emits pure `.patch` bytes to stdout for direct piping into `git apply`. `erratadb patches submit` and `POST /api/v1/patches/validate` validate schema conformance, unified diff hunk syntax, safe relative diff headers, static safety rules for runtime hotfixes, and the 64 KiB payload cap before creating a draft PR or validated bundle.
- **Structured discussion comments:** Per-entry discussion threads and Right-of-Reply notes (`entries/<YYYY>/<EDB-ID>/comments.yaml`, validated by `schema/comment.schema.json`) are exported statically at `/api/v1/comments.json` and served dynamically via `GET/POST /api/v1/comments` and `POST /api/v1/comments/validate`.
- **Chronological activity feed:** `updates/feed.yaml` (validated by `schema/update.schema.json`) is merged with verified advisories, attached patches, paper checks, comments, and maintainer replies into deterministic static outputs (`/api/v1/feed.json`, `/feeds/updates.xml`, `/feeds/updates.json`), filterable via `erratadb feed`, `erratadb_get_feed`, and `GET /api/v1/feed`.

## Paper Checks Governance, Verification States & Code Scanning

ErrataDB maintains a public ledger of papers marked `safe`, `patched`, or `affected` against verified advisories (`papers/checks.yaml`, validated by `schema/paper-check.schema.json` and exported statically to `/api/v1/papers.json` and `/badges/<entry_id>-<status>.svg`):

- **Engine-verified only (zero self-attestation):** Self-attested paper checks are not published on ErrataDB. Every paper check carries an explicit `verification_state` (`replay_verified`, `code_verified`, `pending_verification`, or `disputed`) alongside an engine-verifiable `evidence_tier` (`replay_verified`, `code_inspected`, or `corrigendum_published`).
- **Mandatory evidence URL:** Every paper check submission (whether `safe`, `patched`, or `affected`) requires a valid public `https://` `evidence_url` pointing to a commit-pinned public analysis script URL (verified deterministically by `erratadb papers scan` in `verify-paper-check.yml`, auto-promoting confirmed `safe`/`patched` checks to `code_verified`), an immutable paired replay artifact, or a published corrigendum.
- **Static code & notebook scanning:** `erratadb papers scan` (CLI), `erratadb_scan_paper_code` (MCP), and `POST /api/v1/papers/scan` inspect `.R`, `.Rmd`/`.qmd`, `.py`, and `.ipynb` code plus optional lockfiles or version pins against all advisories' version bounds and trigger/safe-guard patterns, returning `safe`, `patched`, `likely_affected`, or `needs_review` verdicts with line numbers and explicit scope caveats.
- **Shareable receipts:** Both `erratadb papers mark` and `erratadb_mark_paper` validate locally first, stamp `verification_state`, generate plain-text X and Bluesky intent URLs (zero em-dashes) and copyable README badge Markdown (`[![ErrataDB <ID>: <Status>](https://erratadb.org/badges/<ID>-<status>.svg)](https://erratadb.org/entry/<ID>/)`), and only submit to `/api/v1/papers` when explicitly requested (`--submit` without `--dry-run`, or `dry_run: false`).

## MRE Execution Contract

Every `repro.R` or `repro.py` script must:
- Generate small synthetic data inline (zero external downloads, zero network calls).
- Exit `0` when the bug check completes (for `low`-severity hard-crash bugs, catch the expected error via `tryCatch` / `try...except` and record it in the JSON result).
- Write structured JSON to `/tmp/work/result.json` (or print it between `---ERRATADB_RESULT_JSON_BEGIN---` and `---ERRATADB_RESULT_JSON_END---`):

```json
{
  "schema_version": "1.0",
  "reproduced": true,
  "metric_name": "max_abs_lfc_diff",
  "expected_value": 0.0,
  "actual_value": 4.21,
  "max_abs_diff": 4.21,
  "workaround_tested": true,
  "discrepancy_resolved": true,
  "workaround_value": 0.0,
  "details": {}
}
```
