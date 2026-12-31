suppressPackageStartupMessages({
  library(DESeq2)
  library(jsonlite)
})

set.seed(42)
n_d <- 150L
n_g <- 10L
n_de <- 5L
true_disp <- 0.01

donor <- factor(rep(seq_len(n_d), each = 2L))
cond <- factor(rep(c("ctrl", "treat"), times = n_d), levels = c("ctrl", "treat"))
true_lfc <- c(rep(1.0, n_de), rep(0.0, n_g - n_de))

mu_mat <- matrix(10000, nrow = n_g, ncol = 2L * n_d)
mu_mat[, cond == "treat"] <- mu_mat[, cond == "treat"] * (2 ^ true_lfc)
y <- matrix(rnbinom(n_g * 2L * n_d, mu = as.vector(mu_mat), size = 1 / true_disp),
            nrow = n_g, ncol = 2L * n_d,
            dimnames = list(paste0("gene_", seq_len(n_g)), paste0("S", seq_len(2L * n_d))))
storage.mode(y) <- "integer"

dds_base <- DESeqDataSetFromMatrix(
  countData = y,
  colData = DataFrame(donor = donor, cond = cond),
  design = ~ donor + cond
)
sizeFactors(dds_base) <- rep(1.0, ncol(dds_base))

# 1. Default DESeq2 pipeline: C++ det(b) overflows IEEE-754 double -> dispGeneEst clamped to maxDisp (300)
dds_bug <- estimateDispersions(dds_base, quiet = TRUE)
dds_bug <- nbinomWaldTest(dds_bug, quiet = TRUE)
res_bug <- results(dds_bug, name = "cond_treat_vs_ctrl")

bug_disp <- dispersions(dds_bug)
bug_median_disp <- median(bug_disp, na.rm = TRUE)
bug_de_detected <- sum(!is.na(res_bug$padj[seq_len(n_de)]) & res_bug$padj[seq_len(n_de)] < 0.05)
bug_fp <- sum(!is.na(res_bug$padj[(n_de + 1L):n_g]) & res_bug$padj[(n_de + 1L):n_g] < 0.05)

# 2. Workaround: exact Cox-Reid APL dispersion using log-determinant (avoiding IEEE-754 det(X'WX) overflow)
#    For paired design ~ donor + cond, log|X'WX| = sum(log(w0 + w1)) + log(sum(w0 * w1 / (w0 + w1)))
#    (exact unimodular equivalence to determinant(crossprod(X * sqrt(w)), logarithm = TRUE)$modulus).
estimate_cr_disp_logdet <- function(dds_obj, lower = 1e-6, upper = 10.0) {
  cts <- counts(dds_obj, normalized = FALSE)
  grp_ctrl <- colData(dds_obj)$cond == levels(colData(dds_obj)$cond)[1L]
  grp_trt <- !grp_ctrl
  disp_out <- numeric(nrow(cts))
  for (i in seq_len(nrow(cts))) {
    yi <- as.numeric(cts[i, ])
    pair_mean <- 0.5 * (yi[grp_ctrl] + yi[grp_trt])
    ratio <- sum(yi[grp_trt]) / max(sum(yi[grp_ctrl]), 1e-8)
    mu_i <- numeric(length(yi))
    mu_i[grp_ctrl] <- pmax(2.0 * pair_mean / (1.0 + ratio), 1e-8)
    mu_i[grp_trt] <- pmax(2.0 * pair_mean * ratio / (1.0 + ratio), 1e-8)

    neg_apl <- function(log_a) {
      a <- exp(log_a)
      w <- 1.0 / (1.0 / mu_i + a)
      w0 <- w[grp_ctrl]
      w1 <- w[grp_trt]
      s <- w0 + w1
      ld <- sum(log(s)) + log(sum((w0 * w1) / s))
      ll <- sum(dnbinom(yi, mu = mu_i, size = 1.0 / a, log = TRUE))
      -(ll - 0.5 * ld)
    }
    opt <- optimize(neg_apl, interval = c(log(lower), log(upper)))
    disp_out[i] <- exp(opt$minimum)
  }
  disp_out
}

dds_fix <- dds_base
dispersions(dds_fix) <- estimate_cr_disp_logdet(dds_fix)
dds_fix <- nbinomWaldTest(dds_fix, quiet = TRUE)
res_fix <- results(dds_fix, name = "cond_treat_vs_ctrl")

fix_disp <- dispersions(dds_fix)
fix_median_disp <- median(fix_disp, na.rm = TRUE)
fix_de_detected <- sum(!is.na(res_fix$padj[seq_len(n_de)]) & res_fix$padj[seq_len(n_de)] < 0.05)
fix_fp <- sum(!is.na(res_fix$padj[(n_de + 1L):n_g]) & res_fix$padj[(n_de + 1L):n_g] < 0.05)

inflation_ratio <- bug_median_disp / max(fix_median_disp, 1e-12)
reproduced <- isTRUE(bug_median_disp > 10.0 && bug_de_detected == 0L && fix_median_disp < 0.05 && fix_de_detected == n_de)
resolved <- isTRUE(fix_median_disp < 0.05 && fix_de_detected == n_de)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "median_dispersion_estimate",
  expected_value = round(fix_median_disp, 6),
  actual_value = round(bug_median_disp, 6),
  max_abs_diff = round(abs(bug_median_disp - fix_median_disp), 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = round(fix_median_disp, 6),
  details = list(
    deseq2_version = as.character(packageVersion("DESeq2")),
    n_donors = n_d,
    n_samples = 2L * n_d,
    design_columns = ncol(model.matrix(design(dds_base), colData(dds_base))),
    true_dispersion = true_disp,
    bug_median_dispersion = round(bug_median_disp, 6),
    fix_median_dispersion = round(fix_median_disp, 6),
    dispersion_inflation_ratio = round(inflation_ratio, 1),
    bug_de_detected_of_5 = bug_de_detected,
    fix_de_detected_of_5 = fix_de_detected,
    bug_false_positives_of_5 = bug_fp,
    fix_false_positives_of_5 = fix_fp,
    bug_iter_hit_100 = sum(mcols(dds_bug)$dispGeneIter == 100L, na.rm = TRUE)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE, digits = NA)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE, digits = NA), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
