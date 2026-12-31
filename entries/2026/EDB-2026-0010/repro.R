suppressPackageStartupMessages({
  library(limma)
  library(jsonlite)
})

set.seed(42)
G <- 20L; N <- 12L
batch <- factor(rep(c("B1", "B2"), each = 6L))
E <- matrix(rnorm(G * N, mean = 8, sd = 0.2), nrow = G, ncol = N)
# Sample 1 in B1 is a corrupted low-quality sample (+10 log2) heavily downweighted by voomQW
E[1, 1] <- 18.0
W <- matrix(1.0, nrow = G, ncol = N)
W[, 1] <- 1e-4

el <- new("EList", list(E = E, weights = W))

# Explicit weighted OLS ground-truth reference matrix matching removeBatchEffect's exact model
design_bio <- matrix(1, N, 1)
contrasts(batch) <- contr.sum(levels(batch))
X_batch <- model.matrix(~ batch)[, -1, drop = FALSE]
X_full <- cbind(design_bio, X_batch)
adj_ref <- matrix(NA_real_, nrow = G, ncol = N)
for (g in seq_len(G)) {
  fit_g <- lm.wfit(X_full, E[g, ], w = W[g, ])
  beta_batch <- fit_g$coefficients[-seq_len(ncol(design_bio))]
  adj_ref[g, ] <- E[g, ] - as.vector(X_batch %*% beta_batch)
}

# Paired comparison on identical full G x N matrix against weighted OLS reference
adj_bug <- removeBatchEffect(el, batch = batch)
adj_fix <- removeBatchEffect(el$E, batch = batch, weights = el$weights)

err_bug <- max(abs(adj_bug - adj_ref))
err_fix <- max(abs(adj_fix - adj_ref))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(err_bug > 0.5),
  metric_name = "max_abs_log2_error_vs_weighted_ols_ref",
  expected_value = 0.0,
  actual_value = round(err_bug, 6),
  max_abs_diff = round(err_bug - err_fix, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(err_fix < 1e-12),
  workaround_value = signif(err_fix, 6),
  details = list(
    limma_version = as.character(packageVersion("limma")),
    matrix_dim = c(G, N),
    max_abs_err_bug_vs_ref = round(err_bug, 6),
    max_abs_err_fix_vs_ref = signif(err_fix, 6),
    row1_sample2_ref = round(adj_ref[1, 2], 6),
    row1_sample2_bug = round(adj_bug[1, 2], 6),
    row1_sample2_fix = round(adj_fix[1, 2], 6)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
