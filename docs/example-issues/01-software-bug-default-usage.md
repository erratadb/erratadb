> **Example Type:** Real Day-1 Software Bug Report Showcase (Default Usage, Critical)
> **Grounded In Verified Registry Record:** `EDB-2026-0018` (`https://erratadb.org/entry/EDB-2026-0018/`, Ed25519-signed `workaround_verified`)
> **Submission Channel:** Pull Request only (see `.github/PULL_REQUEST_TEMPLATE.md` and `https://erratadb.org/submit/`; archived narrative reference example)

---

### Research Domain

bioinformatics

### Target Package & Ecosystem

DESeq2 (bioconductor)

### Bioconductor Release (Required when ecosystem is bioconductor)

3.20

*(Reproduced in isolated Docker on Bioconductor 3.20 `DESeq2 1.46.0` + `apeglm 1.28.0` and on Bioconductor 3.24 release `DESeq2 1.54.2`; see version status notes below for Bioconductor 3.25 devel `1.55.6+`.)*

### Affected Versions & Component

Bioconductor releases `<= 1.54.x` (verified in Docker on `1.46.0` and `1.54.2`, including with `useReplaced = TRUE`) and devel `< 1.55.6` - `lfcShrink(type = 'apeglm')`

### Upstream Source Locations (Symbol-Anchored)

- `R/results.R :: results (DESeq2 1.46.0:568-575, 1.54.2:599-606)`
- `R/lfcShrink.R :: lfcShrink (DESeq2 1.46.0:373-395, 1.54.2:432-454)`
- `R/priorVar.R :: priorVar (apeglm 1.28.0)`

### Proposed Severity

critical - Silent Systemic (default/standard usage in a widely used package)

### Practical Impact & Exposure ("How Big a Deal Is This?")

- **Mechanism & why it hits default pipelines:** When `DESeq()` runs automatic Cook's distance outlier replacement (enabled by default whenever any identical design-matrix cell has `>= 7` replicates, `minReplicatesForReplace = 7`), replacing an extreme outlier in a sparse gene can leave all replaced counts equal to zero (`nowZero`). `results()` emits `baseMean == 0`, `log2FoldChange == 0`, and `lfcSE == 0` for that row, and `lfcShrink(type = "apeglm")` forwards that `(0, 0)` pair unfiltered into `apeglm:::priorVar()`, which filters only on `!is.na(mle[, 1])`. At variance floor `1e-6`, even a single `lfcSE == 0` row dominates the precision weights and snaps the transcriptome-wide Cauchy prior scale (`prior.scale`) down to the `0.001` floor (producing the diagnostic signature `lfcSE = 0.001443`). Under `apeglm`'s `nbinomCR` dual-start C++ L-BFGS initialization (tracked separately in `EDB-2026-0019`), that narrow prior scale asymmetrically crushes down-regulated genes toward zero across the entire transcriptome without raising any warning or error.
- **Caller reachability (exposed vs immune):** Triggered under standard default `DESeq()` + `lfcShrink(type = "apeglm")` pipelines on any `n >= 7` cohort with at least one Cook's-replaced `nowZero` row. Crucially, this defect persists in Bioconductor 3.24 release `DESeq2 1.54.1`-`1.54.2` even when users explicitly pass `useReplaced = TRUE` to avoid `EDB-2026-0001`. Standard callers with `< 7` replicates per design cell, `minReplicatesForReplace = Inf`, `fitType = "glmGamPoi"` (which sets `minReplicatesForReplace <- Inf`), or `lfcShrink(type = "ashr" | "normal")` are immune.
- **Wild prevalence & real-cohort empirical impact:** Literature queries show widespread adoption of `DESeq2::lfcShrink` (`782` Europe PMC hits and `824` NCBI PMC hits for `"DESeq2" AND "lfcShrink"`; `727` Europe PMC / `782` NCBI PMC / `7,344` GitHub code hits adding `"type"`). Across 190 live PubMed Central DESeq2 cohort replays with `useReplaced = TRUE` enabled, **35 studies** exhibited `apeglm` prior collapse (34 with `nowZero > 0`), asymmetrically crushing **21,269 significant DEGs** (`50.0%` of down-regulated genes vs `21.0%` of up-regulated genes) and dropping median Pearson correlation against `limma-voom` from `0.949` to `0.794`. Open supplementary table screens further documented **12 published papers** (`PC-2026-0009` through `PC-2026-0020`) containing significant rows at the `lfcSE = 0.001443` prior-collapse floor, including Patte et al. (*Nat Commun* 2025, `https://pmc.ncbi.nlm.nih.gov/articles/PMC11880452/`, `2,751 / 7,601` significant rows) and Rediti et al. (*Nat Commun* 2023, `https://pmc.ncbi.nlm.nih.gov/articles/PMC10624889/`, `1,915 / 7,509` significant rows).
- **Upstream status & devel distinction:** Public GitHub issues and PRs on `https://github.com/thelovelab/DESeq2` remain restricted to collaborators (`https://github.com/thelovelab/DESeq2/issues/1`). Bioconductor 3.24 release `1.54.2` remains affected. On Bioconductor 3.25 devel (`>= 1.55.6`, verified on `1.55.19`), PR #141 / commit `06310087` removed automatic Cook's count replacement altogether so `nowZero` rows no longer fire automatically (`prior.scale = 1`, all 60 UP and 60 DOWN DEGs preserved), though `R/lfcShrink.R` and `apeglm:::priorVar()` still lack an `lfcSE <= 0` guard if a user passes a manually constructed `res` containing `lfcSE == 0`.
- **Classification:** Unambiguous numerical/coding defect (missing `lfcSE > 0` filter before empirical prior variance estimation), not a statistical design choice.

### Concrete Breakage Scenario(s): How Does This Break Real Pipelines?

- **Scenario:** Single sparse outlier gene zeroed by Cook's replacement collapses transcriptome-wide `apeglm` shrinkage.
- **Workflow:** Standard 8 vs 8 DESeq2 RNA-seq pipeline (`n = 400` genes: 60 UP at `+3 log2FC`, 60 DOWN at `-3 log2FC`, 279 null genes, plus 1 sparse outlier gene with a single outlier count of `10,000` in sample 1 and `0` elsewhere) calling `DESeq(dds)` followed by `lfcShrink(dds, coef = "group_trt_vs_ctrl", res = res_mle, type = "apeglm")` (reproduces identically with `useReplaced = TRUE`).
- **Expected outcome:** `apeglm` estimates a realistic empirical prior scale (`prior.scale = 1.0` in the verified sandbox fixture) and recovers all `60 / 60` UP DEGs and `60 / 60` DOWN DEGs symmetrically with `0` down-regulated genes crushed below `1e-3` log2FC.
- **Broken outcome:** The single `nowZero` row (`lfcSE == 0`) collapses `prior.scale` `1,000x` from `1.0` to `0.001`, emits `20` significant genes at the `lfcSE = 0.001443` floor, and crushes `17 / 60` true DOWN-regulated DEGs below `1e-3` log2FC (leaving `43 / 60` DOWN DEGs vs `60 / 60` UP DEGs) with zero warnings or errors.
- **Real-world example:** 35/190 PMC DESeq2 cohort replays (`21,269` DEGs crushed asymmetrically) and 12 published supplementary tables (`PC-2026-0009`..`PC-2026-0020`).

### Self-Contained Minimal Reproducible Example (Inline Synthetic Data Only)

Pinned `env.yaml` (Bioconductor 3.20, R 4.4):

```yaml
language: r
runtime_version: "4.4"
bioconductor_release: "3.20"
packages:
  DESeq2: "1.46.0"
  apeglm: "1.28.0"
  jsonlite: "1.8.9"
```

Runnable `repro.R` (zero network calls, zero external files, verified in offline Docker on R 4.4.2):

```r
suppressPackageStartupMessages({
  library(DESeq2)
  library(apeglm)
  library(jsonlite)
})

set.seed(42)
n_per_grp <- 8L   # >= minReplicatesForReplace (default = 7)
n_genes   <- 400L
n_de      <- 120L # 60 symmetric UP (+3 log2FC), 60 symmetric DOWN (-3 log2FC)

group <- factor(rep(c("ctrl", "trt"), each = n_per_grp), levels = c("ctrl", "trt"))
colData <- data.frame(group = group, row.names = paste0("S", seq_len(2L * n_per_grp)))

mu_base <- rep(200, n_genes)
lfc_true <- c(rep(3.0, n_de / 2L), rep(-3.0, n_de / 2L), rep(0.0, n_genes - n_de))
cts <- matrix(0L, nrow = n_genes, ncol = 2L * n_per_grp,
              dimnames = list(paste0("gene_", seq_len(n_genes)), rownames(colData)))
for (i in seq_len(n_genes)) {
  mu_ctrl <- mu_base[i]
  mu_trt  <- mu_base[i] * (2 ^ lfc_true[i])
  cts[i, seq_len(n_per_grp)]             <- as.integer(rnbinom(n_per_grp, mu = mu_ctrl, size = 1 / 0.45))
  cts[i, n_per_grp + seq_len(n_per_grp)] <- as.integer(rnbinom(n_per_grp, mu = mu_trt,  size = 1 / 0.45))
}
storage.mode(cts) <- "integer"

# Inject ONE sparse outlier gene (row 400): 0 everywhere except one sample = 10,000.
# DESeq() replaces the Cook's outlier with trimmed mean 0 across all samples -> single nowZero (lfcSE == 0) row.
cts[n_genes, ] <- 0L
cts[n_genes, 1L] <- 10000L

dds <- DESeqDataSetFromMatrix(countData = cts, colData = colData, design = ~ group)
dds <- suppressMessages(DESeq(dds, quiet = TRUE))

res_mle <- results(dds, name = "group_trt_vs_ctrl")
se0 <- !is.na(res_mle$lfcSE) & (res_mle$lfcSE == 0)

# Unpatched apeglm shrinkage on replaced counts (reproduces even with useReplaced = TRUE)
dds_rep <- dds
if ("replaceCounts" %in% assayNames(dds_rep)) {
  counts(dds_rep) <- counts(dds, replaced = TRUE)
}
res_bug <- suppressMessages(suppressWarnings(
  lfcShrink(dds_rep, coef = "group_trt_vs_ctrl", res = res_mle, type = "apeglm", quiet = TRUE)
))

# Workaround: mask log2FoldChange and lfcSE on rows with lfcSE == 0 before apeglm
res_pat_in <- res_mle
res_pat_in$log2FoldChange[se0] <- NA_real_
res_pat_in$lfcSE[se0] <- NA_real_
res_fix <- suppressMessages(suppressWarnings(
  lfcShrink(dds_rep, coef = "group_trt_vs_ctrl", res = res_pat_in, type = "apeglm", quiet = TRUE)
))

bug_scale <- unname(priorInfo(res_bug)$prior.control$prior.scale)
fix_scale <- unname(priorInfo(res_fix)$prior.control$prior.scale)
collapse_ratio <- fix_scale / max(bug_scale, 1e-12)

dn_idx <- (n_de / 2L + 1L):n_de
up_idx <- seq_len(n_de / 2L)
bug_dn_degs <- sum(!is.na(res_bug$padj[dn_idx]) & res_bug$padj[dn_idx] < 0.05 & abs(res_bug$log2FoldChange[dn_idx]) >= 1)
fix_dn_degs <- sum(!is.na(res_fix$padj[dn_idx]) & res_fix$padj[dn_idx] < 0.05 & abs(res_fix$log2FoldChange[dn_idx]) >= 1)
bug_up_degs <- sum(!is.na(res_bug$padj[up_idx]) & res_bug$padj[up_idx] < 0.05 & abs(res_bug$log2FoldChange[up_idx]) >= 1)
fix_up_degs <- sum(!is.na(res_fix$padj[up_idx]) & res_fix$padj[up_idx] < 0.05 & abs(res_fix$log2FoldChange[up_idx]) >= 1)
bug_dn_crushed <- sum(!is.na(res_bug$padj[dn_idx]) & res_bug$padj[dn_idx] < 0.05 & abs(res_bug$log2FoldChange[dn_idx]) < 1e-3)
fix_dn_crushed <- sum(!is.na(res_fix$padj[dn_idx]) & res_fix$padj[dn_idx] < 0.05 & abs(res_fix$log2FoldChange[dn_idx]) < 1e-3)
lfcse_floor_hits <- sum(!is.na(res_bug$padj) & res_bug$padj < 0.05 & !is.na(res_bug$lfcSE) & res_bug$lfcSE >= 0.00144 & res_bug$lfcSE <= 0.00146)

reproduced <- isTRUE(sum(se0) >= 1L && bug_scale <= 0.005 && fix_scale >= 0.5 && collapse_ratio >= 100 && bug_dn_crushed >= 10L)
resolved <- isTRUE(fix_scale >= 0.5 && fix_dn_crushed == 0L && fix_dn_degs > bug_dn_degs)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "apeglm_prior_scale",
  expected_value = round(fix_scale, 6),
  actual_value = round(bug_scale, 6),
  max_abs_diff = round(abs(fix_scale - bug_scale), 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = round(fix_scale, 6),
  details = list(
    deseq2_version = as.character(packageVersion("DESeq2")),
    apeglm_version = as.character(packageVersion("apeglm")),
    zero_se_rows = sum(se0),
    bug_prior_scale = round(bug_scale, 6),
    fix_prior_scale = round(fix_scale, 6),
    collapse_ratio = round(collapse_ratio, 2),
    bug_up_degs = bug_up_degs,
    bug_down_degs = bug_dn_degs,
    fix_up_degs = fix_up_degs,
    fix_down_degs = fix_dn_degs,
    bug_down_crushed_lt_1e3 = bug_dn_crushed,
    fix_down_crushed_lt_1e3 = fix_dn_crushed,
    lfcse_001443_hits = lfcse_floor_hits
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
```

Observed verified Docker result (`DESeq2 1.46.0`, `apeglm 1.28.0`, R 4.4.2): `zero_se_rows = 1`, `bug_prior_scale = 0.001`, `fix_prior_scale = 1`, `collapse_ratio = 1000`, `bug_up_degs = 60`, `bug_down_degs = 43` (`17` crushed `< 1e-3`), `fix_up_degs = 60`, `fix_down_degs = 60` (`0` crushed), `lfcse_001443_hits = 20`.

### Local Workaround & Caveats (Avoidance vs Exact Fix)

- **Exact uncorrupted fix:** Mask `log2FoldChange` and `lfcSE` to `NA_real_` on all rows where `lfcSE == 0` before passing `res` to `lfcShrink(type = "apeglm")`. This computes the exact uncorrupted `apeglm` Cauchy prior scale. Pair with `useReplaced = TRUE` (on `DESeq2 1.54.1`-`1.54.2`) or a non-mutating `replaceCounts` copy (on `<= 1.54.0`) so Cook's replacement raw-count mismatch (`EDB-2026-0001`) is prevented simultaneously:

```r
lfcShrink_safe_nowzero <- function(dds, coef, useReplaced = TRUE, quiet = TRUE) {
  coef_name <- if (is.numeric(coef)) DESeq2::resultsNames(dds)[coef] else coef
  res_mle <- DESeq2::results(dds, name = coef_name)
  nz <- !is.na(res_mle$lfcSE) & (res_mle$lfcSE == 0)
  if (any(nz)) {
    res_mle$log2FoldChange[nz] <- NA_real_
    res_mle$lfcSE[nz] <- NA_real_
  }
  dds_use <- dds
  if ("useReplaced" %in% names(formals(DESeq2::lfcShrink))) {
    DESeq2::lfcShrink(dds_use, coef = coef_name, res = res_mle, type = "apeglm", useReplaced = useReplaced, quiet = quiet)
  } else {
    if (useReplaced && "replaceCounts" %in% SummarizedExperiment::assayNames(dds_use)) {
      SummarizedExperiment::assays(dds_use)[["counts"]] <- SummarizedExperiment::assays(dds_use)[["replaceCounts"]]
    }
    DESeq2::lfcShrink(dds_use, coef = coef_name, res = res_mle, type = "apeglm", quiet = quiet)
  }
}
```

- **Avoidance alternative (caveat):** Switching to `lfcShrink(type = "ashr")` avoids the `apeglm:::priorVar()` collapse, but is an **avoidance workaround** that changes the shrinkage estimator from a Cauchy prior to a normal-mixture prior.
- **Suggested upstream fix:** Filter out `lfcSE <= 0` / `baseMean == 0` rows inside `R/lfcShrink.R :: lfcShrink()` before calling `apeglm:::priorVar()`, and guard `mle[, 2] <= 0` inside `apeglm:::priorVar()`.

### Honest Negative Controls (When Are Pipelines Safe?)

- Experiments with `< 7` replicates per identical design-matrix cell (Cook's outlier replacement inactive by default).
- Workflows calling `DESeq(..., minReplicatesForReplace = Inf)` or `DESeq(..., fitType = "glmGamPoi")` (which forces `minReplicatesForReplace <- Inf`).
- Workflows using `lfcShrink(type = "ashr")` or `lfcShrink(type = "normal")`.
- Workflows that mask `log2FoldChange` and `lfcSE` to `NA_real_` on rows where `lfcSE == 0` before `lfcShrink(type = "apeglm")`.
- Bioconductor 3.25 devel `DESeq2 >= 1.55.6` (verified on `1.55.19`): PR #141 / commit `06310087` removed automatic Cook's count replacement so `nowZero` replaced rows no longer occur automatically, though manually supplied `lfcSE == 0` rows remain unguarded.

### Primary References

- Verified ErrataDB advisory: `https://erratadb.org/entry/EDB-2026-0018/`
- Related Cook's replacement mismatch advisory: `https://erratadb.org/entry/EDB-2026-0001/`
- Related `apeglm` `nbinomCR` asymmetric crushing advisory: `https://erratadb.org/entry/EDB-2026-0019/`
- Upstream repository & collaborator-only policy notice: `https://github.com/thelovelab/DESeq2` and `https://github.com/thelovelab/DESeq2/issues/1`
