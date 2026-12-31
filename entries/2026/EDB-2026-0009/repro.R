suppressPackageStartupMessages({
  library(sva)
  library(BiocParallel)
  library(jsonlite)
})

# Symmetric matrix with distinct per-gene scales across batches so delta.hat has non-zero
# variance (finite empirical Bayes priors), while every gene has exact batch mean gamma.hat == 0,
# triggering 0/0 = NaN in stock sva:::it.sol()!
set.seed(11)
G <- 10L
scales_b1 <- seq(0.8, 2.0, length.out = G)
scales_b2 <- seq(1.5, 0.7, length.out = G)
dat_exact0 <- cbind(-scales_b1, scales_b1, -scales_b2, scales_b2)
batch <- factor(c(1, 1, 2, 2))

# 1. Stock sva::ComBat() crashes inside it.sol() on 0/0 = NaN
err_msg <- tryCatch(
  {
    invisible(capture.output(suppressMessages(
      ComBat(dat_exact0, batch = batch, BPPARAM = SerialParam())
    )))
    "NO_ERROR"
  },
  error = function(e) conditionMessage(e)
)
crashed <- !identical(err_msg, "NO_ERROR") && grepl("TRUE/FALSE", err_msg, fixed = TRUE)

# 2. Genuine paired full-pipeline ComBat with PATCH-001 it.sol bound in cloned env
it_sol_fix <- function(sdat, g.hat, d.hat, g.bar, t2, a, b, conv = 1e-4) {
  n <- rowSums(!is.na(sdat))
  g.old <- g.hat
  d.old <- d.hat
  change <- 1
  count <- 0
  while (change > conv) {
    g.new <- postmean(g.hat, g.bar, n, d.old, t2)
    sum2 <- rowSums((sdat - g.new %*% t(rep(1, ncol(sdat))))^2, na.rm = TRUE)
    d.new <- postvar(sum2, n, a, b)
    g.denom <- abs(g.old)
    g.denom[!is.na(g.denom) & g.denom == 0] <- 1
    d.denom <- abs(d.old)
    d.denom[!is.na(d.denom) & d.denom == 0] <- 1
    change <- max(abs(g.new - g.old) / g.denom, abs(d.new - d.old) / d.denom)
    g.old <- g.new
    d.old <- d.new
    count <- count + 1
  }
  adjust <- rbind(g.new, d.new)
  rownames(adjust) <- c("g.star", "d.star")
  adjust
}

env_fix <- new.env(parent = asNamespace("sva"))
environment(it_sol_fix) <- env_fix
env_fix$it.sol <- it_sol_fix
ComBat_fix <- sva::ComBat
environment(ComBat_fix) <- env_fix

fix_err <- "NO_ERROR"
res_fix <- tryCatch(
  {
    out_mat <- NULL
    invisible(capture.output(out_mat <- suppressMessages(
      ComBat_fix(dat_exact0, batch = batch, BPPARAM = SerialParam())
    )))
    out_mat
  },
  error = function(e) {
    fix_err <<- conditionMessage(e)
    NULL
  }
)
resolved <- identical(fix_err, "NO_ERROR") && !is.null(res_fix) && identical(dim(res_fix), dim(dat_exact0)) && all(is.finite(res_fix))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(crashed),
  metric_name = "it_sol_zero_division_crash",
  expected_value = "converged_finite",
  actual_value = err_msg,
  max_abs_diff = NULL,
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(resolved),
  workaround_value = if (resolved) "converged_finite" else fix_err,
  details = list(
    sva_version = as.character(packageVersion("sva")),
    error_message_bug = err_msg,
    error_message_fix = fix_err,
    patched_combat_all_finite = resolved,
    patched_combat_dim = if (!is.null(res_fix)) dim(res_fix) else NULL
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, null = "null", pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE, null = "null"), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
