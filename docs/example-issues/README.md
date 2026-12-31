# Reference Submission & Right-of-Reply Examples

> **Submission policy:** All new software advisories (`EDB`), public dataset/portal errata (`EDE`), community `patches/`, and engine-verifiable Paper Checks (`PC`) are submitted **via Pull Request only** (see `.github/PULL_REQUEST_TEMPLATE.md`, `https://erratadb.org/submit/`, `https://erratadb.org/papers/#lookup`, and `agent-skill/SKILL.md`).
>
> GitHub Issues on `erratadb/erratadb` are strictly a calm evidence ledger using the sole template `.github/ISSUE_TEMPLATE/maintainer-reply.yml` for maintainer Right of Reply, upstream fix links, opt-in package subscriptions, and counter-MRE disputes (`blank_issues_enabled: false`). Resolved replies are closed and locked (`lock_reason: resolved`) once recorded in the entry or `comments.yaml`.

---

## Reference Overview

| File | Live Channel | Grounded Record | Kind | Notes |
|---|---|---|---|---|
| [01-software-bug-default-usage.md](01-software-bug-default-usage.md) | Pull Request (`.github/PULL_REQUEST_TEMPLATE.md`) | `EDB-2026-0018` (`DESeq2`, Bioconductor) | Software advisory quality example (default usage, Critical) | Archived narrative example (do not file as Issue) |
| [02-software-bug-non-default-option.md](02-software-bug-non-default-option.md) | Pull Request (`.github/PULL_REQUEST_TEMPLATE.md`) | `EDB-2026-0029` (`DESeq2`, Bioconductor) | Software advisory quality example (non-default option, Moderate) | Archived narrative example (do not file as Issue) |
| [03-dataset-erratum-report.md](03-dataset-erratum-report.md) | Pull Request (`.github/PULL_REQUEST_TEMPLATE.md`) | `EDE-2026-0002` (`GEO` / `GSE203206`) | Dataset erratum quality example (sex-label mismatch, Critical) | Archived narrative example (do not file as Issue) |
| [04-paper-check-submission.md](04-paper-check-submission.md) | Pull Request / `https://erratadb.org/papers/#lookup` | `PC-2026-0002` (`EDB-2026-0001`, Safe control) | Paper check quality example (replay-verified Safe paper) | Archived narrative example (do not file as Issue) |
| [05-maintainer-reply-clarification.md](05-maintainer-reply-clarification.md) | Issue (`.github/ISSUE_TEMPLATE/maintainer-reply.yml`) or PR to `comments.yaml` | `EDB-2026-0010` (`limma` 4.0.1 / 4.1.2 public fix metadata) | **Illustrative Right-of-Reply format template ONLY** | **NO - DO NOT FILE AS-IS** (template for upstream maintainers; never impersonate a maintainer) |

Notes on additional reference patterns already live in the registry:
- For a **PyPI / Python** non-default option advisory (where `bioconductor_release` is omitted), see `entries/2026/EDB-2026-0003/` (`https://erratadb.org/entry/EDB-2026-0003/`).
- For a **portal comparator mapping** dataset erratum spanning multiple portals (`GEPIA2`, `GEPIA3`, `UCSC Xena`, `UCSCXenaShiny`), see `datasets/2026/EDE-2026-0001/` (`https://erratadb.org/dataset/EDE-2026-0001/`).
- For an **affected** `replay_verified` Paper Check paired with a 40-char commit-pinned GitHub analysis script URL, see `PC-2026-0007` in `papers/checks.yaml` and `papers/replays/PC-2026-0007.json`.

---

## What Quality Bar These Examples Demonstrate

1. **Software Bug Report - Default Usage (`01`):** Complete `bioconductor_release` pin (`3.20`), symbol-anchored source locations (`R/lfcShrink.R :: lfcShrink (DESeq2 1.46.0:373-395, 1.54.2:432-454)`), thorough "how big a deal is this?" impact & caller-reachability write-up grounded in 190 real-cohort replays and 12 published papers, inline synthetic R MRE matching `/tmp/work/result.json`, honest exact-fix vs avoidance workaround distinction, and negative controls (`unaffected_regimes`).
2. **Software Bug Report - Non-Default Option (`02`):** Honest exposure calibration for a rare opt-in path (`niter > 1` on weighted `DESeqDataSet` objects): explains why `niter` exists (`DEXSeq` / `zinbwave`), names every immune standard wrapper, reports exact 0-hit Europe PMC and NCBI PMC wild-prevalence queries supporting `moderate` severity, and discloses that keeping `niter = 1` is an **avoidance workaround** returning a different estimator rather than a multi-iteration exact fix.
3. **Dataset Erratum Report (`03`):** Strictly neutral, Australian-defamation-safe reporting of observable primary measurements (`38/39` Alzheimer's samples discordant vs `8/8` Healthy controls concordant; `4.43` log2-unit axis separation gap), explicit scope limitation (`>= 25` chars), SHA-256-pinned public NCBI GEO FTP URLs, zero `<`/`>` angle brackets or em-dashes in prose, and concrete analyst remediation.
4. **Paper Check Submission (`04`):** Demonstrates that Paper Checks actively clear **Safe** papers (`PC-2026-0002`, Yasumizu et al., *Nature Communications* 2022, `PMC9305039`) with zero self-attestation, using exact verified DOI/PMCID/PMID metadata and an immutable `replay_verified` `evidence_url` from `papers/checks.yaml`, plus notes on the 40-char commit-pinned script URL format for `code_inspected` checks.
5. **Maintainer Right-of-Reply Template (`05`):** Illustrates how an upstream package maintainer links exact release and devel fix versions, commit URLs, and guidance for pinned older environments via `.github/ISSUE_TEMPLATE/maintainer-reply.yml` (or a PR to `comments.yaml`). Explicitly marked as a format template with placeholder maintainer identity so it is never mistaken for or filed as a real third-party post.
