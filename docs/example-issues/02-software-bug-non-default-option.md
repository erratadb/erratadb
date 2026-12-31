> **Example Type:** Real Day-1 Software Bug Report Showcase (Non-Default Option, Moderate)
> **Grounded In Verified Registry Record:** `EDB-2026-0029` (`https://erratadb.org/entry/EDB-2026-0029/`, Ed25519-signed `workaround_verified`)
> **Submission Channel:** Pull Request only (see `.github/PULL_REQUEST_TEMPLATE.md` and `https://erratadb.org/submit/`; archived narrative reference example)

---

### Research Domain

bioinformatics

### Target Package & Ecosystem

DESeq2 (bioconductor)

### Bioconductor Release (Required when ecosystem is bioconductor)

3.20

*(Reproduced in isolated Docker across Bioconductor release versions `1.40.2`, `1.46.0` [Bioc 3.20], `1.48.2` [Bioc 3.21], `1.50.2` [Bioc 3.22], `1.52.0` [Bioc 3.23], `1.54.2` [Bioc 3.24], and devel `1.55.19` [Bioc 3.25].)*

### Affected Versions & Component

All releases since commit `ef4f4c4` (2017) through Bioconductor 3.24 release `1.54.2` and devel `1.55.19` - `estimateDispersionsGeneEst(niter > 1)`

### Upstream Source Locations (Symbol-Anchored)

- `R/core.R :: estimateDispersionsGeneEst (DESeq2 1.46.0:778-789, 1.54.2:818-829, 1.55.19:1041-1052)`
- `src/DESeq2.cpp :: fitDisp (DESeq2 1.46.0-1.55.19:194-206)`

### Proposed Severity

moderate - Detectable Distortion or Rare Edge Case (0 confirmed wild hits)

### Practical Impact & Exposure ("How Big a Deal Is This?")

- **Why the non-default option exists:** The `niter` parameter on `estimateDispersionsGeneEst()` was introduced in commit `57b0a93` (2014) for `DEXSeq` (which forwards `niter = 10` by default to alternate NB GLM mean and dispersion updates, though unweighted `DEXSeq` carries no observation-weights assay). On ordinary unweighted group designs (`linearMu = TRUE`), group means are already exact at `niter = 1`. However, attaching an `assays(dds)[["weights"]]` matrix (`useWeights = TRUE`, for example `zinbwave` single-cell observation weights) forces `linearMu <- FALSE`, so NB GLM means depend on `alpha_hat` and multi-iteration refinement (`niter > 1`) becomes meaningful.
- **Which default callers are immune:** All standard `DESeq2` wrapper pipelines (`DESeq()`, `estimateDispersions()`, `DESeqParallel()`, `rlog()`, `vst()`, and `varianceStabilizingTransformation()`) never expose `niter` and always invoke `estimateDispersionsGeneEst()` with hardcoded `niter = 1`. Those default pipelines are 100% immune, as are direct `estimateDispersionsGeneEst(dds, niter = 1)` calls, unweighted `DEXSeq::estimateDispersions(niter = 10)` runs, and `type = "glmGamPoi"`.
- **Root cause & git-history proof of coding bug:** On iteration `>= 2`, `estimateDispersionsGeneEst()` subsets `counts`, `fitMu`, and `log_alpha` to `fitidx` (the rows whose dispersion changed by `> 0.05`), but passes the full un-subsetted `weights` matrix (`weightsSEXP = weights` instead of `weights[fitidx, , drop = FALSE]`) into C++ `fitDispWrapper()`. Because C++ `fitDisp()` indexes `weights.row(i)` for `i = 0 .. sum(fitidx) - 1`, genes in `fitidx` silently inherit the first `sum(fitidx)` rows' observation weights, breaking row-independence. Upstream git history confirms a partial-fix coding bug: commit `ef4f4c4` (Feb 2017) left `weights` un-subsetted at 3 call sites, commit `6969808` (Apr 2018, `"fix weights matrix subsetting for disp refit"`) fixed the two `fitDispGridWrapper()` sites right below to `weights[refitDisp, , drop = FALSE]` while missing `fitDispWrapper()`, and commit `f9eaa56` (Feb 2023) later fixed a separate `niter > 1` bug in the `glmGamPoi` branch.
- **Real-cohort impact vs verified wild-prevalence scan:** In a live weighted TCGA-BRCA (`10 vs 10`, `2,000` genes) replay with `niter = 2`, `510 / 2,000` genes (`25.5%`) shifted by `> 1%` and `133` genes shifted by `> 50%` (max `14.2x` relative error) compared with properly subsetted weights, with `0` impact under `niter = 1` or unweighted data. However, automated wild-literature queries found only `4` Europe PMC and `4` NCBI PMC hits for `"DESeq2" AND "estimateDispersionsGeneEst"` and **0 Europe PMC and 0 NCBI PMC hits** mentioning `"DESeq2"`, `"estimateDispersionsGeneEst"`, and `"niter"` (even before filtering for weighted data). Because exposure is strictly limited to a rare direct opt-in call with 0 confirmed wild hits, severity is honestly calibrated as **moderate** (`estimated_prevalence: edge_case`) rather than `critical` or `high`.
- **Upstream status:** Public issues/PRs on `https://github.com/thelovelab/DESeq2` remain restricted to collaborators (`https://github.com/thelovelab/DESeq2/issues/1`). Un-subsetted `weightsSEXP = weights` remains present through release `1.54.2` (line 826) and devel `1.55.19` (line 1049).

### Concrete Breakage Scenario(s): How Does This Break Real Pipelines?

- **Scenario:** Gene 40 inherits a low-index gene's `0.001` outlier weight on `niter = 2`, silently shifting its dispersion estimate by `~0.30` and breaking row-independence.
- **Workflow:** 50-gene weighted `DESeqDataSet` where Genes 1-10 carry observation weight `0.001` on sample 1 and Gene 40 carries full weight `1.0` on an outlier count of `10,000` in sample 1, fitted with `estimateDispersionsGeneEst(dds, niter = 2)`.
- **Expected outcome:** Gene 40's `dispGeneEst` inside the 50-gene weighted object matches its isolated single-gene 2-iteration estimate (`4.6412`), invariant to unrelated rows' weights.
- **Broken outcome:** `estimateDispersionsGeneEst(dds, niter = 2)` passes un-subsetted `weights` into `fitDispWrapper()`, shifting Gene 40's `dispGeneEst` silently to `4.9378` (`abs_diff = 0.2966`) because C++ `fitDisp()` reads sample 1 weight `0.001` from a low-index row instead of row 40.
- **Real-world benchmark:** Weighted TCGA-BRCA (`10 vs 10`, `2,000` genes, `niter = 2`): `510 / 2,000` genes shifted `> 1%`, `133` shifted `> 50%`, max `14.2x` relative error.

### Self-Contained Minimal Reproducible Example (Inline Synthetic Data Only)

Pinned `env.yaml` (Bioconductor 3.20, R 4.4):

```yaml
language: r
runtime_version: "4.4"
bioconductor_release: "3.20"
packages:
  DESeq2: "1.46.0"
  jsonlite: "1.8.9"
```

Runnable `repro.R` (zero network calls, zero external files, verified in offline Docker on R 4.4.2):

```r
suppressPackageStartupMessages({
  library(DESeq2)
  library(jsonlite)
})

set.seed(123)
dds <- makeExampleDESeqDataSet(n = 50L, m = 10L, betaSD = 1)
dds <- estimateSizeFactors(dds, quiet = TRUE)

# Assign distinct observation weights: Genes 1-10 have weight 0.001 on sample 1,
# while Gene 40 has full weight 1.0 on sample 1 (which carries an outlier count 10,000).
w <- matrix(runif(50L * 10L, 0.2, 1.0), nrow = 50L, ncol = 10L)
w[1:10, 1L] <- 0.001
w[11:50, 1L] <- 1.0
counts(dds)[40L, 1L] <- 10000L
assays(dds, withDimnames = FALSE)[["weights"]] <- w

# 1. Buggy path: estimateDispersionsGeneEst(..., niter = 2) passes un-subsetted `weights`
#    into fitDispWrapper() on iter >= 2, applying a low-index gene's 0.001 weight to Gene 40.
dds_bug <- estimateDispersionsGeneEst(dds, niter = 2L, quiet = TRUE)
bug_disp_g40 <- as.numeric(mcols(dds_bug)$dispGeneEst[40L])

# 2. Ground truth for Gene 40 fitted alone (no other rows to misalign weights against)
dds_alone <- estimateDispersionsGeneEst(dds[40L, ], niter = 2L, quiet = TRUE)
exp_disp_g40 <- as.numeric(mcols(dds_alone)$dispGeneEst[1L])

# 3. Avoidance workaround: keep default niter = 1 (iter 1 evaluates all rows without subsetting fitidx)
dds_fix <- estimateDispersionsGeneEst(dds, niter = 1L, quiet = TRUE)
fix_disp_g40 <- as.numeric(mcols(dds_fix)$dispGeneEst[40L])
fix_alone_n1 <- as.numeric(mcols(estimateDispersionsGeneEst(dds[40L, ], niter = 1L, quiet = TRUE))$dispGeneEst[1L])

bug_diff <- abs(bug_disp_g40 - exp_disp_g40)
fix_diff <- abs(fix_disp_g40 - fix_alone_n1)

reproduced <- isTRUE(bug_diff > 0.1 && fix_diff < 1e-10)
resolved <- isTRUE(fix_diff < 1e-10 && abs(fix_disp_g40 - exp_disp_g40) < 0.01)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "gene40_dispGeneEst_weight_misalignment",
  expected_value = round(exp_disp_g40, 6),
  actual_value = round(bug_disp_g40, 6),
  max_abs_diff = round(bug_diff, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = round(fix_disp_g40, 6),
  details = list(
    deseq2_version = as.character(packageVersion("DESeq2")),
    bug_niter2_full_dds_gene40 = round(bug_disp_g40, 6),
    expected_niter2_isolated_gene40 = round(exp_disp_g40, 6),
    bug_abs_diff = round(bug_diff, 6),
    workaround_niter1_full_dds_gene40 = round(fix_disp_g40, 6),
    workaround_niter1_isolated_gene40 = round(fix_alone_n1, 6),
    workaround_abs_diff = signif(fix_diff, 4)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
```

Observed verified Docker result (`DESeq2 1.40.2` through `1.55.19`): `expected_niter2_isolated_gene40 = 4.6412`, `bug_niter2_full_dds_gene40 = 4.9378` (`bug_abs_diff = 0.2966`), `workaround_niter1_full_dds_gene40 = 4.6417` (matching isolated `niter = 1` within `6.217e-15`).

### Local Workaround & Caveats (Avoidance vs Exact Fix)

- **Avoidance workaround (NOT an exact multi-iteration fix):** Keep `niter = 1` (the default) on weighted `DESeqDataSet` objects to bypass the un-subsetted `fitidx` path on iteration `>= 2`:

```r
# Avoidance workaround on weighted DESeqDataSet objects (e.g., zinbwave weights):
dds <- estimateDispersionsGeneEst(dds, niter = 1)
```

- **Explicit caveats:** Setting `niter = 1` is an **avoidance workaround** that returns a different estimator (the 1-iteration estimate, `4.6417` in the MRE) rather than the 2-iteration alternating mean-dispersion estimate (`4.6412` when Gene 40 is fitted alone; a `0.0005` gap on this fixture, though larger gaps can occur if weighted GLM means shift substantially after iteration 1). If multi-iteration (`niter > 1`) alternating refinement is genuinely needed on weighted data (for example, combining `zinbwave` weights with `DEXSeq`-style `niter > 1`), fit genes individually via `estimateDispersionsGeneEst(dds[i, ], niter = k)` or patch `R/core.R :: estimateDispersionsGeneEst()` locally to pass `weightsSEXP = weights[fitidx, , drop = FALSE]`.
- **Suggested upstream fix:** Inside `R/core.R :: estimateDispersionsGeneEst()` (`DESeq2 1.46.0:786`, `1.54.2:826`, `1.55.19:1049`), pass `weightsSEXP = weights[fitidx, , drop = FALSE]` to `fitDispWrapper()`, matching the `weights[refitDisp, , drop = FALSE]` subsetting already applied to `fitDispGridWrapper()` in commit `6969808`.

### Honest Negative Controls (When Are Pipelines Safe?)

- Standard `DESeq2` wrapper pipelines (`DESeq()`, `estimateDispersions()`, `DESeqParallel()`, `rlog()`, `vst()`, `varianceStabilizingTransformation()`), all of which call `estimateDispersionsGeneEst()` with hardcoded `niter = 1`.
- Direct `estimateDispersionsGeneEst(dds, niter = 1)` calls (no `fitidx` subsetting occurs on iteration 1).
- Unweighted workflows without an `assays(dds)[["weights"]]` matrix (including standard unweighted `DEXSeq::estimateDispersions(niter = 10)` runs, and standard unweighted group designs where `linearMu = TRUE` is exact at `niter = 1`).
- `estimateDispersionsGeneEst(..., type = "glmGamPoi")` (does not call `fitDispWrapper()`).

### Primary References

- Verified ErrataDB advisory: `https://erratadb.org/entry/EDB-2026-0029/`
- Upstream source file: `https://github.com/thelovelab/DESeq2/blob/devel/R/core.R`
- Upstream collaborator-only policy notice: `https://github.com/thelovelab/DESeq2/issues/1`
