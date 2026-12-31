suppressPackageStartupMessages({
  library(DESeq2)
  library(apeglm)
  library(jsonlite)
})

set.seed(42)
n_a <- 10L
n_b <- 10L
n_genes <- 200L

# Synthetic 10 vs 10 cohort demonstrating all three lfcShrink() raw-count mismatch behaviours:
#   - G3  (hidden_to_zero):     true +2.0 log2FC gene with a 3,250 spike in control A1 -> crushed near 0 (same-sign, silent)
#   - G45 (spurious_inflation): true  0.0 log2FC null gene with a 15,000 spike in treated B1 -> inflated to ~+4 log2FC (same-sign, silent)
#   - G1  (sign_reversal):      true +2.0 log2FC gene with an 80,000 spike in control A1 -> flipped negative (minority case)
mu_a <- rep(100, n_genes)
true_lfc <- rep(0, n_genes)
true_lfc[1:20] <- 2.0
true_lfc[21:40] <- -2.0
mu_b <- mu_a * (2 ^ true_lfc)

counts_mat <- matrix(0L, nrow = n_genes, ncol = n_a + n_b)
for (g in seq_len(n_genes)) {
  counts_mat[g, 1:n_a] <- as.integer(rnbinom(n_a, mu = mu_a[g], size = 20))
  counts_mat[g, (n_a + 1):(n_a + n_b)] <- as.integer(rnbinom(n_b, mu = mu_b[g], size = 20))
}
counts_mat[1, 1] <- 80000L
counts_mat[3, 1] <- 3250L
counts_mat[45, n_a + 1] <- 15000L
rownames(counts_mat) <- paste0("G", seq_len(n_genes))
colnames(counts_mat) <- c(paste0("A", seq_len(n_a)), paste0("B", seq_len(n_b)))

coldata <- data.frame(
  condition = factor(c(rep("A", n_a), rep("B", n_b)), levels = c("A", "B")),
  row.names = colnames(counts_mat)
)

dds <- DESeqDataSetFromMatrix(counts_mat, coldata, design = ~ condition)
dds <- DESeq(dds, quiet = TRUE)

res_mle <- results(dds, name = "condition_B_vs_A")
res_bug <- lfcShrink(dds, coef = "condition_B_vs_A", res = res_mle, type = "apeglm", quiet = TRUE)
res_bug_s <- lfcShrink(dds, coef = "condition_B_vs_A", res = res_mle, type = "apeglm", svalue = TRUE, quiet = TRUE)
res_bug_t <- lfcShrink(dds, coef = "condition_B_vs_A", res = res_mle, type = "apeglm", lfcThreshold = 1, quiet = TRUE)
res_bug_nt <- lfcShrink(dds, coef = "condition_B_vs_A", res = res_mle, type = "normal", lfcThreshold = 1, quiet = TRUE)

# Hardened non-mutating workaround
dds_fix <- dds
if ("replaceCounts" %in% assayNames(dds_fix) && isTRUE(any(mcols(dds_fix)$replace, na.rm = TRUE))) {
  assays(dds_fix)[["counts"]] <- assays(dds_fix)[["replaceCounts"]]
}
res_mle_fix <- res_mle
zero_se <- !is.na(res_mle_fix$lfcSE) & res_mle_fix$lfcSE == 0
if (any(zero_se)) {
  res_mle_fix$log2FoldChange[zero_se] <- NA_real_
  res_mle_fix$lfcSE[zero_se] <- NA_real_
}
res_fix <- lfcShrink(dds_fix, coef = "condition_B_vs_A", res = res_mle_fix, type = "apeglm", quiet = TRUE)
res_fix_s <- lfcShrink(dds_fix, coef = "condition_B_vs_A", res = res_mle_fix, type = "apeglm", svalue = TRUE, quiet = TRUE)
res_fix_t <- lfcShrink(dds_fix, coef = "condition_B_vs_A", res = res_mle_fix, type = "apeglm", lfcThreshold = 1, quiet = TRUE)
res_fix_nt <- lfcShrink(dds_fix, coef = "condition_B_vs_A", res = res_mle_fix, type = "normal", lfcThreshold = 1, quiet = TRUE)

fmt_sig <- function(x) {
  v <- unname(x)
  if (is.na(v) || !is.finite(v)) return("NA")
  if (v == 0) return("0")
  if (v < 0.001) return(formatC(v, format = "e", digits = 2))
  return(as.character(signif(v, 3)))
}

mk_example <- function(idx, id, label, tag, scenario) {
  list(
    id = id,
    gene = rownames(counts_mat)[idx],
    label = label,
    tag = tag,
    scenario = scenario,
    replaced = isTRUE(mcols(dds)$replace[idx]),
    wald_mle_lfc = round(unname(res_mle$log2FoldChange[idx]), 4),
    wald_padj = fmt_sig(res_mle$padj[idx]),
    reported_lfc = round(unname(res_bug$log2FoldChange[idx]), 4),
    expected_lfc = round(unname(res_fix$log2FoldChange[idx]), 4),
    reported_svalue = fmt_sig(res_bug_s$svalue[idx]),
    expected_svalue = fmt_sig(res_fix_s$svalue[idx]),
    reported_lfc1_svalue = fmt_sig(res_bug_t$svalue[idx]),
    expected_lfc1_svalue = fmt_sig(res_fix_t$svalue[idx]),
    reported_normal_lfc1_pvalue = fmt_sig(res_bug_nt$pvalue[idx]),
    expected_normal_lfc1_pvalue = fmt_sig(res_fix_nt$pvalue[idx])
  )
}

ex_hidden <- mk_example(
  3L,
  "hidden_to_zero",
  "Hidden DEG (crushed near zero)",
  "Same-sign · silent",
  "True +2.0 log2FC gene with a single 3,250 count spike in control A1"
)
ex_inflate <- mk_example(
  45L,
  "spurious_inflation",
  "Null gene inflated (false positive)",
  "Same-sign · silent",
  "True 0.0 log2FC null gene with a single 15,000 count spike in treated B1"
)
ex_flip <- mk_example(
  1L,
  "sign_reversal",
  "Opposite-sign reversal",
  "Sign reversed (~19%)",
  "True +2.0 log2FC gene with an extreme 80,000 count spike in control A1"
)

bug_hidden <- unname(res_bug$log2FoldChange[3])
fix_hidden <- unname(res_fix$log2FoldChange[3])
bug_inflate <- unname(res_bug$log2FoldChange[45])
fix_inflate <- unname(res_fix$log2FoldChange[45])
bug_flip <- unname(res_bug$log2FoldChange[1])
fix_flip <- unname(res_fix$log2FoldChange[1])

diff_hidden <- abs(bug_hidden - fix_hidden)
diff_inflate <- abs(bug_inflate - fix_inflate)
diff_flip <- abs(bug_flip - fix_flip)

repro_ok <- isTRUE(
  diff_hidden > 1.2 && abs(bug_hidden) < 0.25 &&
  diff_inflate > 2.0 &&
  diff_flip > 1.5 && (unname(res_mle$log2FoldChange[1]) > 0) && (bug_flip < 0)
)
resolved_ok <- isTRUE(
  fix_hidden > 1.2 &&
  abs(fix_inflate) < 0.5 &&
  fix_flip > 1.0
)

opt_in_resolved <- FALSE
if (isTRUE(repro_ok) && "useReplaced" %in% names(formals(DESeq2::lfcShrink))) {
  res_opt <- tryCatch(
    lfcShrink(dds, coef = "condition_B_vs_A", res = res_mle, type = "apeglm", useReplaced = TRUE, quiet = TRUE),
    error = function(e) NULL
  )
  if (!is.null(res_opt)) {
    opt_in_resolved <- isTRUE(
      unname(res_opt$log2FoldChange[3]) > 1.2 &&
      abs(unname(res_opt$log2FoldChange[45])) < 0.5 &&
      unname(res_opt$log2FoldChange[1]) > 1.0
    )
  }
}

out_details <- list(
  deseq2_version = as.character(packageVersion("DESeq2")),
  apeglm_version = as.character(packageVersion("apeglm")),
  significance_note = "Default lfcShrink() copies Wald padj from results(dds) untouched (creating silent LFC-vs-padj contradictions); passing svalue = TRUE or lfcThreshold > 0 recomputes s-values and thresholded p-values from the raw-count posterior.",
  examples = list(ex_hidden, ex_inflate, ex_flip)
)
if (isTRUE(opt_in_resolved)) {
  out_details$opt_in_fix_available <- TRUE
  out_details$opt_in_fix_arg <- "useReplaced = TRUE"
}

out <- list(
  schema_version = "1.0",
  reproduced = repro_ok,
  metric_name = "hidden_deg_shrunk_lfc",
  expected_value = round(fix_hidden, 6),
  actual_value = round(bug_hidden, 6),
  max_abs_diff = round(diff_hidden, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved_ok,
  workaround_value = round(fix_hidden, 6),
  details = out_details
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
