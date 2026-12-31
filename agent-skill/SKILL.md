---
name: erratadb
description: Check scientific software environments, lockfiles, dataset accessions, and analysis scripts against ErrataDB's execution-verified software bug advisories (EDB) and public dataset/portal errata (EDE), inspect or apply downloadable patches, track chronological ecosystem updates, list or mark papers (safe, patched, affected) with honest verification states, or scaffold, validate, sandbox-verify, and submit new proof-carrying software or dataset reports via MCP, CLI, or HTTPS API.
---

# ErrataDB Agent Skill

Use ErrataDB (`https://erratadb.org`, with domain-scoped views such as `https://bio.erratadb.org` for bioinformatics; operational skill hosted directly at `https://erratadb.org/skill.md`) in three workflows:

1. **Software pre-flight checks (`EDB-YYYY-NNNN`):** Check R/Python environments and lockfiles before running `DESeq2`, `apeglm`, `PyDESeq2`, `sva` (`ComBat` / `ComBat_seq`), `limma`, `edgeR`, `lmQCM`, or other scientific software pipelines.
2. **Public dataset & portal accession checks (`EDE-YYYY-NNNN`):** Check public repository accessions and portals (e.g., TCGA, GTEx, GEO, GEPIA/GEPIA2, UCSC Xena, cBioPortal) for verified sample-label swaps, cohort contamination, portal mapping errors, or frozen metadata defects before reusing public cohorts.
3. **Proof-carrying submissions & paper checks:** File new execution-verified software advisories (`EDB`), pinned dataset/portal errata (`EDE`), or engine-verifiable Paper Checks (`PC`).

Choose whichever integration path fits your environment:

---

## Path A: Stdio MCP Server (`erratadb-mcp`)

Install the lightweight `erratadb` package once (`pip install erratadb` or zero-setup `uvx erratadb check .`; zero-install HTTPS API is also live at `https://erratadb.org/api/v1/`), then register `erratadb-mcp` in your MCP client config (Claude Code, Antigravity, Cursor, Codex):

```json
{
  "mcpServers": {
    "erratadb": {
      "command": "erratadb-mcp"
    }
  }
}
```

### MCP Tools

| Tool | Purpose |
|---|---|
| `erratadb_check_environment` | Check an environment from `packages` list, lockfile/directory `path`, or raw `lockfile_text` (supports optional `domain` filter). |
| `erratadb_check_accessions` | Check public dataset or portal accessions (e.g., `TCGA-LAML`, `GSE203206`, `GTEx`) against verified `EDE-YYYY-NNNN` dataset/portal errata. |
| `erratadb_list_datasets` | Filter verified `EDE-YYYY-NNNN` dataset/portal errata by `accession`, `portal`, `defect_class`, `status`, or free-text query `q`. |
| `erratadb_get_dataset` | Fetch full `EDE` dataset erratum JSON, offline slice JSON, or Markdown report for an ID (e.g. `EDE-2026-0001`). |
| `erratadb_scaffold_dataset` | Scaffold a schema-valid `EDE` dataset erratum (`entry.json` + bounded offline `slice.json` template). |
| `erratadb_validate_dataset` | Validate an `EDE` dataset directory or inline `{entry, slice_text}` against `dataset-erratum.schema.json`, neutral copy lint, and `slice_sha256`. |
| `erratadb_submit_dataset` | Locally validate and submit an `EDE` dataset erratum via `POST /api/v1/datasets` (supports `dry_run: true`). |
| `erratadb_lint_dataset` | Run Layer 1 registry/mirror lint rules and Layer 2 primary-matrix QC on a count matrix and/or metadata table. |
| `erratadb_check_dois` | Check a list of cited DOIs (or BibTeX/reference text) against recorded ErrataDB Paper Checks (`safe`, `patched`, `affected`) and official external notices. |
| `erratadb_search` | Search software advisories (`EDB`) by free-text query, `domain`, `package`, `ecosystem`, `severity`, `min_severity`, `failure_mode`, or `status`. |
| `erratadb_get_entry` | Fetch full software advisory JSON, copy-paste `workaround`, `mre`, or `markdown` for an entry ID (e.g. `EDB-2026-0001`). |
| `erratadb_scaffold_submission` | Generate schema-valid `entry.yaml`, `repro.R`/`repro.py`, and `env.yaml` (in-memory or written to `target_dir`, with `domain` defaulting to `bioinformatics`). |
| `erratadb_validate_submission` | Validate an `entry_dir` OR inline `{entry_yaml, mre_code, env_yaml}` against schema, MRE safety rules, `env.yaml`, duplicates, and digests. |
| `erratadb_submit_submission` | Locally validate and submit via `/api/submit` (supports `dry_run: true` and `remote_validate: true`). |
| `erratadb_list_paper_checks` | List verified Paper Checks filtered by `entry_id`, `status` (`safe`/`patched`/`affected`), `package`, `doi`, `pmcid`, `evidence_tier`, `verification_state`, or `q`. |
| `erratadb_mark_paper` | Validate an engine-verifiable Paper Check (requires a public `https://` `evidence_url` on a trusted scientific/code/archive host and `evidence_tier`: `code_inspected`, `replay_verified`, `table_audited`, `literature_audited`, or `corrigendum_published`; new external submissions enter as `pending_verification`), generate X/Bluesky share links and README badge Markdown, and optionally POST (`dry_run: false`). |
| `erratadb_scan_paper_code` | Scan `.R`, `.Rmd`/`.qmd`, `.py`, `.ipynb` code and optional lockfiles/package pins against all ErrataDB advisories for trigger and safe-guard patterns. |
| `erratadb_list_patches` | List downloadable parallel community and upstream patches filtered by `entry_id`, `package`, `kind`, or `verification_status` (set `include_diff: true` to return raw unified diff text and SHA-256 digests). |
| `erratadb_get_feed` | Retrieve the chronological ErrataDB news and activity feed filtered by `type` (`advisory`, `dataset`, `patch`, `paper`, `upstream`, `reply`, `comment`), `package`, `entry_id`, and `limit`. |

### MCP Resources

- `erratadb://llms.txt`: compact discovery index of endpoints, software advisories, and dataset errata.
- `erratadb://entries`: JSON collection of verified software advisories (`EDB`).
- `erratadb://entry/<id>`: clean Markdown software advisory (append `.json` for full JSON).
- `erratadb://datasets`: JSON collection of verified public dataset & portal errata (`EDE`).
- `erratadb://dataset/<id>`: JSON receipt (`application/json`) for a verified public dataset erratum.
- `erratadb://papers`: JSON registry of Paper Checks (`safe`, `patched`, `affected`) with explicit `verification_state`.
- `erratadb://patches`: JSON index of attached parallel patches (`unified_diff`, `runtime_hotfix`, `fork_branch`).
- `erratadb://feed`: chronological JSON activity feed of advisories, dataset errata, patches, paper checks, upstream releases, and formal Right of Reply updates.

---

## Path B: Unified `erratadb` CLI

Install:

```bash
# Zero-setup run with uvx, or install from PyPI
uvx erratadb check .
pip install erratadb

# Zero-install HTTPS API alternative (no Python package required)
curl -s https://erratadb.org/api/v1/entries.json | jq '.count'
```

### 1. Pre-Flight Environment & Dataset Accession Checks

```bash
# Export exact runtime session manifest (R base helper or Python CLI; zero expression data or private IDs)
Rscript -e 'source("https://erratadb.org/export.R"); erratadb_export(datasets = c("GSE203206", "TCGA-LAML"))'
erratadb export -d GSE203206 -d TCGA-LAML -o erratadb.manifest.json

# Unified check in the current project directory (erratadb.manifest.json + lockfiles + code linter + dataset accessions)
erratadb check . --format json

# Pre-flight lint a count matrix and/or metadata table (also usable from R via /verifiers/erratadb_lint.R)
erratadb datasets lint --matrix counts.tsv --metadata meta.tsv --out-dir lint_out

# Check public dataset/portal accessions against verified EDE dataset errata
erratadb check --accession TCGA-LAML --accession GSE203206 --format json

# Pipe pip freeze or R sessionInfo() directly
pip freeze | erratadb check --stdin --format md

# Check inline package pins directly (filter optionally by --domain; erratadb-check is also installed)
erratadb check --pkg DESeq2==1.46.0 --pkg pydeseq2==0.7.0 --domain bioinformatics --format json

# Search software advisories and extract a copy-paste workaround or MRE script
erratadb search --domain bioinformatics --package DESeq2 --min-severity high
erratadb show EDB-2026-0001 --workaround-only
erratadb show EDB-2026-0001 --mre
```

For every matched Critical or High severity software advisory:
1. Inspect `unaffected_regimes` to confirm whether your study design sits inside a documented safe negative-control boundary (for example, `n < 7` per design cell for `EDB-2026-0001`).
2. If your analysis falls inside `trigger_conditions`, pull the verified workaround (`erratadb show <ID> --workaround-only`) and apply it before reporting results.

### 2. Inspect, Validate & Submit Public Dataset / Portal Errata (`EDE`)

```bash
# List and filter verified public dataset & portal errata
erratadb datasets list --format md
erratadb datasets list --portal GEPIA2 --accession TCGA-LAML --format json

# Show full dataset erratum details, scope boundaries, and downstream actions
erratadb datasets show EDE-2026-0001 --format md

# Scaffold, validate, and dry-run submit a new pinned dataset/portal erratum
erratadb datasets scaffold --dir ./EDE-DRAFT-1 --accession GSE000000 --portal GEO --component "Deposited expression matrix" --profile sex-label-mismatch-v1
erratadb datasets validate ./EDE-DRAFT-1 --format json
erratadb datasets submit ./EDE-DRAFT-1 --dry-run
```

Every `EDE` dataset submission must:
- Pair `entry.json` with a bounded (`<= 65,536` byte) offline `slice.json` whose SHA-256 matches `entry.slice_sha256`.
- State strictly observable file, metadata, or portal measurements (neutral copy lint blocks accusatory/intent language, private paths, invisible characters, and prompt-injection delimiters).

### 3. Inspect Patches & Activity Feed

```bash
# List downloadable parallel patches by advisory, package, or kind
erratadb patches list --package limma --format md
erratadb patches show EDB-2026-0010 --patch PATCH-001
erratadb patches show EDB-2026-0010 --raw | git apply --check

# Inspect chronological ecosystem updates (advisories, datasets, patches, papers, upstream fixes)
erratadb feed --limit 20
erratadb feed --type upstream --package limma --format md
erratadb feed --type dataset --format md
```

### 4. Scan Paper Code & Mark Papers (`safe`, `patched`, `affected`)

Paper Checks carry an explicit `evidence_tier` and `verification_state` (`replay_verified` for paired count replays, `code_inspected`/`code_verified` strictly for commit-pinned author scripts or corrigenda, `table_audited` for published supplementary-table/full-text XML audits, `literature_audited` for external-cohort/literature audits, `user_submitted` for private-code local browser scans, plus `pending_verification` and `disputed`; unverified self-attestation is disallowed). Every submission requires a public `https://` `--evidence-url` (link shorteners and ephemeral pastebins are blocked; unlisted domains are routed to manual URL review) and enters as `pending_verification` until verified by CI code scan or independent audit.

```bash
# Check cited DOIs in a BibTeX or reference file against ErrataDB Paper Checks & official publisher notices
erratadb check-refs manuscript.bib --format json

# Scan R/Python analysis scripts, notebooks, and lockfiles against all ErrataDB advisories
erratadb papers scan analysis.R renv.lock --format json
erratadb papers scan notebook.ipynb --pkg pydeseq2==0.7.0

# List Paper Checks filtered by advisory, status, package, verification state, DOI, or free text
erratadb papers list --entry EDB-2026-0001 --status safe
erratadb papers list --package DESeq2 --verification-state replay_verified --format md

# Mark a paper safe (dry-run by default: validates locally with commit-pinned evidence URL)
erratadb papers mark \
  --entry EDB-2026-0001 --status safe \
  --evidence-tier code_inspected \
  --title "Example Study Title" --authors "Doe et al." \
  --url "https://doi.org/10.1000/example" \
  --evidence-url "https://raw.githubusercontent.com/org/repo/0123456789abcdef0123456789abcdef01234567/analysis.R" \
  --reason "Uses lfcShrink(type = 'ashr'), unaffected by EDB-2026-0001." \
  --dry-run
```

### 5. Scaffold, Validate, Verify & Submit a New Software Bug Report (`EDB`)

```bash
# 1. Scaffold schema-valid starter files (pre-wired with /tmp/work/result.json contract)
erratadb init ./EDB-DRAFT-1 --domain bioinformatics --package MyPkg --ecosystem pypi --language python --component run_model --severity high

# 2. Edit entry.yaml, repro.py (or repro.R), and env.yaml, then validate locally
erratadb validate ./EDB-DRAFT-1 --format json

# 3. Run isolated --network=none Docker sandbox verification (inside a cloned ErrataDB repo)
erratadb verify ./EDB-DRAFT-1 --update-entry

# 4. Dry-run payload check, then submit via HTTPS API or draft GitHub PR
erratadb submit ./EDB-DRAFT-1 --dry-run
erratadb submit ./EDB-DRAFT-1 --endpoint https://erratadb.org/api/submit
```

---

## Path C: Zero-Install HTTPS Endpoints

When operating without Python package installation, query `https://erratadb.org` directly (canonical permalinks live on `https://erratadb.org/entry/<EDB-ID>` and `https://erratadb.org/dataset/<EDE-ID>`):

- **Discovery, skill & schemas:**
  - `GET https://erratadb.org/skill.md` (this operational skill document)
  - `GET https://erratadb.org/llms.txt` (compact index) and `/llms-full.txt` (full Markdown compendium of EDB + EDE entries)
  - `GET https://erratadb.org/openapi.json` (OpenAPI 3.1.0 spec), `/.well-known/erratadb.json`, `/keys/trusted_signers.json` (Ed25519 public signing keys), `/verifiers/verify_dataset.py` (standalone dataset verifier matching `verification_report.input_digests.verifier_sha256`), `/verifiers/erratadb_lint.R` (R wrapper for dataset pre-flight lint), `/export.R` (zero-dependency base-R runtime manifest exporter for `erratadb.manifest.json`), `/api/v1/lint-rules.json` (dataset pre-flight lint rules), `/robots.txt`, and `/sitemap.xml`
  - `POST https://erratadb.org/api/v1/check` accepts `erratadb.manifest.json` directly: `curl -sS -X POST https://erratadb.org/api/v1/check -H "Content-Type: application/json" -d @erratadb.manifest.json`
  - `GET https://erratadb.org/api/v1/schemas/{entry,verification,submit,paper-check,external-notice,patch,comment,update,version-matrix,dataset-erratum,dataset-verification,subscription}.schema.json`
- **Static advisory, dataset, patch, status-note, feed, and paper-check reads (unlimited CDN):**
  - `GET https://erratadb.org/entries/<ID>.md` and `/api/v1/entries/<ID>.json` (software advisories)
  - `GET https://erratadb.org/datasets/<ID>.md`, `/datasets/<ID>.slice.json`, and `/api/v1/datasets/<ID>.json` (public dataset & portal errata, including `verifier_url: "/verifiers/verify_dataset.py"`)
  - `GET https://erratadb.org/api/v1/entries.json`, `/api/v1/datasets.json`, `/api/v1/domains/<domain>.json`, `/api/v1/packages/<slug>.json`, `/api/v1/papers.json`, `/api/v1/papers/replays/<PC-ID>.json`, `/api/v1/notices.json`, `/api/v1/patches.json`, `/api/v1/comments.json`, `/api/v1/feed.json`, and `/cli-index.json`
  - `GET https://erratadb.org/patches/<ID>/<patch_file>` (raw downloadable `.patch`, `.R`, or `.py` files as listed in each patch's `raw_url`)
  - `GET https://erratadb.org/feeds/all.xml`, `/feeds/all.json` (EDB + EDE), `/feeds/datasets.xml`, `/feeds/datasets.json` (EDE only), `/feeds/updates.xml`, and `/feeds/updates.json` (Atom 1.0 and JSON Feed 1.1)
  - `GET https://erratadb.org/badges/<ID>-<safe|patched|affected>.svg` (flat README status badges)
- **Dynamic check, search, dataset, paper-check, code-scan, validation, and submission:**
  - `GET https://erratadb.org/api/health`
  - `GET https://erratadb.org/api/v1/search?domain=bioinformatics&package=DESeq2&min_severity=high`
  - `GET https://erratadb.org/api/v1/datasets?accession=TCGA-LAML&portal=GEPIA2`
  - `POST https://erratadb.org/api/v1/datasets/validate` and `POST https://erratadb.org/api/v1/datasets` (validate / submit `EDE` dataset erratum + offline `slice_text`)
  - `GET https://erratadb.org/api/v1/feed?type=upstream&package=limma&limit=20` (also `/feed/?type=upstream`, `?type=dataset`, `?type=paper`)
  - `GET https://erratadb.org/api/v1/papers?entry_id=EDB-2026-0001&status=safe` (also supports `doi=<doi1>,<doi2>` lookup with separated `external_notices`)
  - `GET https://erratadb.org/api/v1/notices?notice_type=retraction`
  - `POST https://erratadb.org/api/v1/check` with `{"packages": [{"name": "DESeq2", "version": "1.46.0"}]}` or `{"lockfile_text": "..."}`
  - `POST https://erratadb.org/api/v1/papers/scan` with `{"code_text": "...", "filename": "analysis.R", "packages": [...]}`
  - `POST https://erratadb.org/api/v1/papers/validate` and `POST https://erratadb.org/api/v1/papers`
  - `GET https://erratadb.org/api/v1/patches?entry_id=EDB-2026-0010` (read-only CI-verified patches; `POST /api/v1/patches` is maintainer-authenticated only, and public patch PR submissions are disabled)
  - `GET https://erratadb.org/api/v1/comments?entry_id=EDB-2026-0001` (read-only status notes; ErrataDB operates as a sterile code-and-evidence ledger with public commenting disabled on `POST /api/v1/comments` returning HTTP 403 `public_comments_disabled`, while maintainers and study authors can submit a formal Right of Reply or counter-MRE via GitHub `maintainer-reply.yml` or `complaints@erratadb.org`)
  - `POST https://erratadb.org/api/v1/validate` and `POST https://erratadb.org/api/submit` (or `/api/v1/submit`)

### Submission Hygiene & MRE Contract

- **Prompt-injection & URL hygiene:** All text fields across `EDB`, `EDE`, `PC`, and `PATCH` submissions are deterministically scanned at ingest and CI to reject invisible Unicode/bidi/tag smuggling (`U+E0000` to `U+E007F`), HTML comments in prose, fake harness/system delimiters, and link shorteners/pastebins. Unlisted evidence hosts are routed to manual URL review.
- **MRE contract:** Every `repro.R` or `repro.py` must generate small synthetic data inline (zero network calls, zero external URLs, zero shell escapes), write only under `/tmp/work/result.json`, print the same JSON between `---ERRATADB_RESULT_JSON_BEGIN---` and `---ERRATADB_RESULT_JSON_END---`, and exit `0` when the check completes.
- **Optional multi-case proof rows (`details.examples[]`):** Alongside scalar `expected_value`/`actual_value`, any MRE may emit `details.examples[]` (1..12 test cases, `maxItems: 12` in `/api/v1/schemas/verification.schema.json`) with generic fields (`id`, `label`, `subject`, `tag`, `scenario`, `reported_value`, `expected_value`, and optional `metrics: [{label, reported, expected}]`). A single case uses the single-metric proof slip + number line, while 2..12 cases automatically render the multi-case proof figure and multi-row per-version Docker comparison table.
