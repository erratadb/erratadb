# ErrataDB Governance & Editorial Policy

## 1. Constitutional Verification Boundary & CVE-Style Ledger Posture

> **Constitutional Rule:** *If a `--network=none` container cannot deterministically prove it, ErrataDB does not publish it.*

- **Sterile, cold CVE-style ledger:** ErrataDB operates as a neutral, verifiable technical registry modelled on security CVE advisories rather than a discussion forum or editorial blog. Records state reproducible code, file, or portal measurements with explicit scope boundaries and zero commentary on author or maintainer intent.
- **Active Scope (`EDB-YYYY-NNNN`, `EDE-YYYY-NNNN`, `PC-YYYY-NNNN`):** Execution-verified correctness bugs in research software, offline-verified public dataset and portal errata backed by SHA-256-pinned slices, downloadable package patches, formal verbatim Right-of-Reply and counter-MRE dispute records, and evidence-tiered Paper Checks.
- **Permanent Exclusions:** ErrataDB never hosts wet-lab image forensics, misconduct allegations, accusations of author/maintainer intent, social-media paraphrases, or subjective peer-review critiques.
- **Non-reuse of retired identifiers:** Reserved or withdrawn draft IDs (`EDB-*`, `EDE-*`, `PC-*`) are permanently retired and never reassigned, so numeric identifier sequences in the public ledger may contain non-contiguous gaps.

## 2. No Maintainer Veto, No Unverified Claims

- **Unverified reports stay out of the public directory.** Every published entry must pass schema validation, static safety checks, isolated `--network=none` Docker verification, independent scientific/editorial review, and Ed25519 receipt signing under `keys/trusted_signers.json`.
- **No maintainer veto over verified behavior.** Reproducible scientific defects are published regardless of whether upstream calls the behavior a design trade-off, locks its issue tracker, declines to backport, or does not respond.
- **Historical persistence.** When upstream fixes a bug in a newer release, the ErrataDB entry is updated to show `patched_in_version` / `patched_in_devel_version` and credit the fix; it is never deleted, because labs running pinned environments remain exposed.

## 3. Cryptographic Attestation, Disabled Public Commenting & Right of Reply

- **Zero self-approval:** External Pull Requests can never self-sign `verification.json`, forge `version_matrix.yaml` Docker claims, or self-declare `code_verified` / `replay_verified` paper checks.
- **Transparent provenance:** Every signed `verification.json` records its exact `runner_identity`, container digest, input SHA-256 digests, and Ed25519 signature verifiable offline against `keys/trusted_signers.json`.
- **PR-only submissions (`EDB`, `EDE`, `PC`, `patches/`):** All new software advisories, public dataset/portal errata, Paper Checks, and community patches enter strictly via GitHub Pull Request (directly or via `https://erratadb.org/submit/`, `https://erratadb.org/papers/#lookup`, `erratadb submit`, or `agent-skill/SKILL.md`) so every submission is auto-verified inside `--network=none` Docker CI. Blank GitHub Issues and bug/dataset/paper submission issue templates are disabled (`.github/ISSUE_TEMPLATE/config.yml`).
- **Public commenting disabled:** Open public discussion threads, third-party commentary, and social-media paraphrases are disabled across ErrataDB.
- **Formal Right of Reply & counter-MRE disputes only:** A Right of Reply or empirical dispute is recorded **only** when a package maintainer or study author submits a direct statement or counter-MRE via `.github/ISSUE_TEMPLATE/maintainer-reply.yml` (the sole enabled Issue template), a direct Pull Request, or `complaints@erratadb.org`. Maintainer and author responses are posted verbatim alongside primary code, commit, or replay evidence. Substantiated empirical disagreements set `disputed` status and display both empirical results side-by-side with exact numbers and primary links. Once a verified reply or counter-MRE is recorded in the entry or `comments.yaml`, the issue is closed and locked (`lock_reason: resolved`).

## 4. Paper Check Evidence Tiers

Every Paper Check (`papers/checks.yaml`) declares an explicit evidence tier and matching verification state so downstream readers can distinguish full computational replays from static or tabular audits (XML and supplementary-table audits are never labelled `code_verified`):

- **`replay_verified`:** Paired computational replay executed against primary deposited count/matrix data with an archived SHA-256-pinned replay artifact (`papers/replays/PC-YYYY-NNNN.json`).
- **`code_verified` (`evidence_tier: code_inspected`):** Deterministic inspection of a public, commit-pinned analysis script or Methods code path verifying trigger or guard conditions.
- **`table_audited`:** Direct numerical audit of published supplementary tables (for example, detecting exact `apeglm` prior-collapse floor signatures) without raw-count execution replay.
- **`literature_audited`:** Full-text XML and figure/claim audit cross-checked against independent primary cohorts (used where portal or dataset comparator defects affect published claims without a standalone raw-data code replay).
- **`corrigendum_published`:** Backed directly by an official publisher corrigendum, erratum, or retraction notice URL.

## 5. Abandoned-Upstream Fix Policy

- When an upstream package is unmaintained, unresponsive, or declines backports (for example, `sva`), ErrataDB hosts minimal audited fixes directly under `entries/2026/<ID>/patches/` gated by `verify-patch.yml` (unified diff structural checks, path safety, static safety scans, and SHA-256 digest binding).
- ErrataDB does not preemptively maintain package forks; a read-only, Issues-OFF `erratadb/<pkg>` mirror repository is spun up later only if labs specifically ask for `remotes::install_github()` installation.

## 6. Attribution Separation & Opt-In Subscriptions

- **Explicit attribution separation in schema:** Every entry separates `submitted_by` (who authored and submitted the verified ErrataDB entry and MRE) from `credit.discovered_by` and `credit.prior_literature` (primary-source credit for original discoverers and prior reports, backed by issue or DOI URLs) and `discovered_at` (original discovery date). Prior-discovery attribution can be amended on request via a factual metadata Pull Request with primary-source URLs.
- **Opt-in notifications:** Maintainers can opt in to proactive notifications by opening a PR updating `subscriptions/packages.yaml`, using the `Maintainer Reply` issue template, or subscribing directly to free static Atom/JSON feeds on `https://erratadb.org/subscribe/`.
