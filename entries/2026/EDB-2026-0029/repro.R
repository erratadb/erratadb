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
#    into fitDispWrapper() on iter >= 2, applying a low-index gene's 0.001 weight to Gene 40!
dds_bug <- estimateDispersionsGeneEst(dds, niter = 2L, quiet = TRUE)
bug_disp_g40 <- as.numeric(mcols(dds_bug)$dispGeneEst[40L])

# 2. Ground truth for Gene 40 fitted alone (no other rows to misalign weights against)
dds_alone <- estimateDispersionsGeneEst(dds[40L, ], niter = 2L, quiet = TRUE)
exp_disp_g40 <- as.numeric(mcols(dds_alone)$dispGeneEst[1L])

# 3. Workaround: keep default niter = 1 (iter 1 evaluates all rows without subsetting fitidx)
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
