# ErrataDB Public Registry & Offline Verifier

**Independent, container-verified, CVE-style public ledger of scientific correctness bugs in research software (`EDB`) and public dataset/portal errata (`EDE`).**

- **Live Registry & API:** <https://erratadb.org>
- **AI Agent Discovery:** <https://erratadb.org/llms.txt>, <https://erratadb.org/skill.md>, <https://erratadb.org/openapi.json>

> **Verification standard:** Every published entry ships with an offline (`--network=none`) reproducible proof: either a self-contained minimal reproducible example (`repro.R` / `repro.py` + `env.yaml`) for software advisories (`EDB-YYYY-NNNN`), or a bounded SHA-256-pinned primary-file slice (`slice.json`) for public dataset/portal errata (`EDE-YYYY-NNNN`), paired with an Ed25519-signed `verification.json` receipt verifiable against [`keys/trusted_signers.json`](keys/trusted_signers.json).

---

## Repository Contents

| Path | Contents |
|---|---|
| `entries/<YYYY>/EDB-<YYYY>-<NNNN>/` | Software correctness advisories (`entry.yaml`, `repro.R`/`repro.py`, `env.yaml`, signed `verification.json`, optional `version_matrix.yaml`, formal Right-of-Reply `comments.yaml`, `patches/`) |
| `datasets/<YYYY>/EDE-<YYYY>-<NNNN>/` | Public dataset & portal errata (`entry.json`, bounded `slice.json`, signed `verification.json`) |
| `papers/` | Evidence-tiered Paper Checks (`checks.yaml`, `replays/`) across `replay_verified`, `code_verified`, `table_audited`, `literature_audited`, and `corrigendum_published` tiers, plus neutral pointers to official publisher/Crossref/PubMed notices (`external_notices.yaml`) |
| `updates/feed.yaml` | Curated ecosystem status milestones |
| `subscriptions/packages.yaml` | Opt-in maintainer feed/webhook preferences |
| `schema/` | Draft 2020-12 JSON Schemas for all ErrataDB record types |
| `keys/trusted_signers.json` | Public Ed25519 verification keys used to attest `verification.json` receipts |
| `runner/` | Open `--network=none` Docker verification harness (`Dockerfile.r`, `Dockerfile.py`, `execute_mre.py`, `verify_dataset.py`) |
| `agent-skill/SKILL.md` | Operational instructions for AI coding agents querying or validating ErrataDB records |

---

## Verify Any Record Locally

Every entry can be checked and re-executed independently without trusting ErrataDB's servers:

```bash
# Install minimal validation dependencies
pip install pyyaml "jsonschema[format-nongpl]" packaging

# 1. Validate all schemas and Ed25519 receipt signatures against keys/trusted_signers.json
python scripts/validate_db.py --require-signed

# 2. Verify a single receipt signature directly
python scripts/sign_receipt.py verify entries/2026/EDB-2026-0001/verification.json

# 3. Re-execute a software MRE inside an offline (--network=none) Docker container
docker build -f runner/Dockerfile.r -t erratadb-sandbox-r:local runner
docker build -f runner/Dockerfile.py -t erratadb-sandbox-py:local runner
python runner/execute_mre.py entries/2026/EDB-2026-0001

# 4. Re-execute a public dataset erratum slice inside --network=none Docker
python runner/verify_dataset.py --docker datasets/2026/EDE-2026-0001
```

---

## Check Your Own Project Environment

Export a small zero-PHI session summary (`erratadb.manifest.json`: loaded/transitive package versions, whitelisted public accession prefixes, and structural feature-ID flags, never expression values or private sample names) and check it locally with `erratadb check` or at <https://erratadb.org/check/>:

```bash
# R (zero-dependency base R)
Rscript -e 'source("https://erratadb.org/export.R"); erratadb_export()'

# Python / CLI
erratadb export -d GSE203206 -o erratadb.manifest.json
erratadb check erratadb.manifest.json
```

---

## Ledger Posture, Submitting Findings & Maintainer Right of Reply

- **Cold CVE-style ledger (public commenting disabled):** ErrataDB is a technical evidence ledger, not an open discussion forum. Public commenting is disabled and social-media paraphrases are never posted. Reserved or withdrawn draft IDs (`EDB-*`, `EDE-*`, `PC-*`) are permanently retired and never reused, which explains non-contiguous ID gaps.
- **Explicit attribution separation:** Every record separates `submitted_by` (who authored the verified ErrataDB entry/MRE) from `credit.discovered_by` and `credit.prior_literature` (primary-source credit for prior discoverers backed by issue/DOI URLs, amendable on request via a factual metadata PR).
- **Pull Request only for all new findings and patches (`EDB`, `EDE`, `PC`, `patches/`):** Fork this repository (or use the web submission forms at <https://erratadb.org/submit/> and <https://erratadb.org/papers/#lookup>, or the `erratadb` CLI / [`agent-skill/SKILL.md`](agent-skill/SKILL.md), which open draft Pull Requests), add your files under `entries/<YYYY>/EDB-<YYYY>-<NNNN>/`, `datasets/<YYYY>/EDE-<YYYY>-<NNNN>/`, `papers/submissions/`, or `entries/<YYYY>/<ID>/patches/`, run `python scripts/validate_db.py`, and follow [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md). Every PR is auto-verified in isolated `--network=none` Docker containers (`verify-submission.yml`, `verify-dataset.yml`, `verify-patch.yml`, `validate-schema.yml`).
- **Formal Right of Reply & counter-MRE disputes only:** Blank issues and submission issue templates are disabled ([`.github/ISSUE_TEMPLATE/config.yml`](.github/ISSUE_TEMPLATE/config.yml)). A Right of Reply or dispute is recorded only when a package maintainer or study author submits a direct statement or counter-MRE via [`.github/ISSUE_TEMPLATE/maintainer-reply.yml`](.github/ISSUE_TEMPLATE/maintainer-reply.yml) or `complaints@erratadb.org` (or a direct PR), and is posted verbatim alongside code/commit evidence. Resolved issues are closed and locked (`lock_reason: resolved`).
- **Paper Check evidence tiers:** Paper Checks explicitly distinguish `replay_verified`, `code_verified`, `table_audited`, `literature_audited`, and `corrigendum_published` tiers so table and full-text XML audits are never mislabelled as code verification.
- **Abandoned-upstream fix policy (for example, `sva`):** When an upstream package is unmaintained, unresponsive, or declines backports, ErrataDB hosts minimal audited fixes directly under `entries/2026/<ID>/patches/` gated by `verify-patch.yml` (inspect and apply with `git apply` or `erratadb patches show <ID> --raw`). Read-only, Issues-OFF `erratadb/<pkg>` mirror repositories are spun up later only if labs specifically ask for `remotes::install_github()` installation.
- **Takedown & Corrections:** Email `complaints@erratadb.org` or open a Maintainer Reply issue.

---

## Documentation & Licensing

- [SPEC.md](SPEC.md): Record schemas, 4-level Severity rubric, and MRE execution contract.
- [GOVERNANCE.md](GOVERNANCE.md): Verification standard, CVE-style ledger policy, Paper Check evidence tiers, attribution separation, Right of Reply, and dispute protocol.
- **Data & schemas:** [CC-BY-4.0](https://creativecommons.org/licenses/by/4.0/) | **Offline verifier (`runner/`):** [MIT License](LICENSE).
