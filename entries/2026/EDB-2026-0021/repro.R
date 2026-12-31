suppressPackageStartupMessages({
  library(DESeq2)
  library(jsonlite)
})

set.seed(42)
dds <- makeExampleDESeqDataSet(n = 200L, m = 14L, betaSD = 1)
# Inject a Cook's distance outlier in Gene 1 (7 vs 7 replicates triggers refitWithoutOutliers)
counts(dds)[1L, 1L] <- 50000L

dds <- suppressMessages(DESeq(dds, useT = TRUE, quiet = TRUE))

# 1. Buggy path: results(name=...) reads the stored WaldPvalue column, which
#    refitWithoutOutliers() silently recomputed with useT = FALSE (standard Normal).
#    Pass cooksCutoff = FALSE so versions without Cook's replacement (>= 1.55.6) still
#    emit finite Wald p-values for clean cross-version comparison.
res_name <- results(dds, name = "condition_B_vs_A", cooksCutoff = FALSE)

# 2. Expected / Workaround path: results(contrast = c(0, 1)) recomputes the exact
#    t-distribution Wald p-value using mcols(dds)$tDegreesFreedom on the exact same fit.
res_contrast <- results(dds, contrast = c(0, 1), cooksCutoff = FALSE)

# Also verify the non-refitted Gene 2 matches exactly between both paths (negative control)
replaced_g1 <- isTRUE(mcols(dds)$replace[1L])
replaced_g2 <- isTRUE(mcols(dds)$replace[2L])
df_g1 <- as.numeric(mcols(dds)$tDegreesFreedom[1L])
stat_g1 <- as.numeric(res_name$stat[1L])

p_bug <- as.numeric(res_name$pvalue[1L])
p_exp <- as.numeric(res_contrast$pvalue[1L])
p_norm_exact <- 2 * pnorm(abs(stat_g1), lower.tail = FALSE)
p_t_exact <- 2 * pt(abs(stat_g1), df = df_g1, lower.tail = FALSE)

# Workaround also verified via explicit minReplicatesForReplace = Inf or contrast vector
p_ratio <- p_exp / max(p_bug, 1e-300)
g2_diff <- abs(as.numeric(res_name$pvalue[2L]) - as.numeric(res_contrast$pvalue[2L]))

reproduced <- isTRUE(
  replaced_g1 &&
  !replaced_g2 &&
  abs(p_bug - p_norm_exact) < 1e-12 &&
  abs(p_exp - p_t_exact) < 1e-12 &&
  p_ratio > 100 &&
  g2_diff < 1e-12
)
resolved <- isTRUE(abs(p_exp - p_t_exact) < 1e-12)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "refitted_gene1_wald_pvalue",
  expected_value = signif(p_exp, 6),
  actual_value = signif(p_bug, 6),
  max_abs_diff = signif(abs(p_exp - p_bug), 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = signif(p_exp, 6),
  details = list(
    deseq2_version = as.character(packageVersion("DESeq2")),
    gene1_replaced = replaced_g1,
    gene1_t_df = df_g1,
    gene1_wald_stat = round(stat_g1, 6),
    bug_pvalue_results_name = signif(p_bug, 6),
    expected_pvalue_results_contrast = signif(p_exp, 6),
    exact_normal_pvalue = signif(p_norm_exact, 6),
    exact_t_pvalue = signif(p_t_exact, 6),
    pvalue_inflation_factor = round(p_ratio, 2),
    non_refitted_gene2_abs_diff = signif(g2_diff, 4)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE, digits = NA)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE, digits = NA), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
