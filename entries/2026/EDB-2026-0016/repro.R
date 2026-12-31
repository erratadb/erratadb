suppressPackageStartupMessages({
  library(lmQCM)
  library(jsonlite)
})

set.seed(42)
# 1. Synthetic correlated expression matrix with negative signed correlations (reproduces v0.2.4 normalization=TRUE NaN crash)
n_samp <- 20L; n_genes <- 40L
z <- rnorm(n_samp)
expr <- matrix(rnorm(n_genes * n_samp, sd = 0.4), nrow = n_genes, ncol = n_samp)
expr[1:15, ]  <- expr[1:15, ]  + matrix(rep(z, each = 15L), nrow = 15L)
expr[16:35, ] <- expr[16:35, ] - matrix(rep(z, each = 20L), nrow = 20L)
rownames(expr) <- paste0("G", seq_len(n_genes))
colnames(expr) <- paste0("S", seq_len(n_samp))

norm_err_bug <- tryCatch(
  {
    invisible(capture.output(suppressWarnings(lmQCM(expr, gamma = 0.4, minClusterSize = 3, normalization = TRUE))))
    "NO_ERROR"
  },
  error = function(e) conditionMessage(e)
)
norm_res_fix <- tryCatch(
  {
    invisible(capture.output(r <- lmQCM(expr, gamma = 0.4, minClusterSize = 3, positiveCorrelation = TRUE, normalization = TRUE)))
    length(r@clusters.id)
  },
  error = function(e) -1L
)

# 2. 5-node clique drop=FALSE crash + safe clique guard
W5 <- matrix(0.9, 5, 5); diag(W5) <- 0
clique_err <- tryCatch(
  { localMaximumQCM(W5); "NO_ERROR" },
  error = function(e) conditionMessage(e)
)
safe_localMaximumQCM <- function(cMatrix, gamma = 0.55, t = 1, lambda = 1) {
  off <- cMatrix[row(cMatrix) != col(cMatrix)]
  if (nrow(cMatrix) > 1L && all(off >= gamma * max(off))) {
    return(list(seq_len(nrow(cMatrix))))
  }
  localMaximumQCM(cMatrix, gamma = gamma, t = t, lambda = lambda)
}
clique_fix_ok <- tryCatch(
  {
    r_clq <- safe_localMaximumQCM(W5)
    length(r_clq) == 1L && identical(sort(r_clq[[1]]), 1:5)
  },
  error = function(e) FALSE
)

# 3. Empty filtered merge 1:0 crash + safe empty-merge guard
merge_err <- tryCatch(
  { merging_lmQCM(list(1:5, 6:9), beta = 0.4, minClusterSize = 10); "NO_ERROR" },
  error = function(e) conditionMessage(e)
)
safe_merging_lmQCM <- function(clusters, beta = 0.4, minClusterSize = 10) {
  kept <- Filter(function(cl) length(cl) >= minClusterSize, clusters)
  if (length(kept) <= 1L) return(kept)
  merging_lmQCM(kept, beta = beta, minClusterSize = minClusterSize)
}
merge_fix_ok <- tryCatch(
  {
    r_mrg <- safe_merging_lmQCM(list(1:5, 6:9), beta = 0.4, minClusterSize = 10)
    is.list(r_mrg) && length(r_mrg) == 0L
  },
  error = function(e) FALSE
)

crashes_reproduced <- sum(c(
  !identical(norm_err_bug, "NO_ERROR"),
  !identical(clique_err, "NO_ERROR"),
  !identical(merge_err, "NO_ERROR")
))
crashes_after_workaround <- sum(c(
  !(norm_res_fix > 0L),
  !isTRUE(clique_fix_ok),
  !isTRUE(merge_fix_ok)
))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(crashes_reproduced == 3L),
  metric_name = "reproduced_v024_crash_paths",
  expected_value = 0L,
  actual_value = as.integer(crashes_reproduced),
  max_abs_diff = as.numeric(crashes_reproduced),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(crashes_after_workaround == 0L),
  workaround_value = as.integer(crashes_after_workaround),
  details = list(
    lmQCM_version = as.character(packageVersion("lmQCM")),
    norm_crash_message = norm_err_bug,
    norm_workaround_modules = norm_res_fix,
    clique_crash_message = clique_err,
    clique_workaround_ok = isTRUE(clique_fix_ok),
    empty_merge_crash_message = merge_err,
    empty_merge_workaround_ok = isTRUE(merge_fix_ok),
    crashes_after_workaround = as.integer(crashes_after_workaround)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
