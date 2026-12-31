suppressPackageStartupMessages({
  library(sva)
  library(jsonlite)
})

set.seed(1)
G <- 30L; n1 <- 750L; n2 <- 20L
dat <- matrix(rnorm(G * (n1 + n2)), nrow = G)
batch <- factor(c(rep("B1", n1), rep("B2", n2)))

# 1. Stock sva::ComBat(par.prior = FALSE) on full matrix
invisible(capture.output(res_bug <- suppressMessages(ComBat(dat, batch = batch, par.prior = FALSE))))
nan_bug <- sum(is.nan(res_bug))
nan_frac_bug <- nan_bug / length(res_bug)

# 2. Genuine paired full-pipeline ComBat with PATCH-001 log-sum-exp int.eprior bound in cloned env
int_eprior_lse <- function(sdat, g.hat, d.hat) {
  g.star <- d.star <- NULL
  r <- nrow(sdat)
  for (i in 1:r) {
    g <- g.hat[-i]
    d <- d.hat[-i]
    x <- sdat[i, !is.na(sdat[i, ])]
    n <- length(x)
    j <- numeric(n) + 1
    dat_i <- matrix(as.numeric(x), length(g), n, byrow = TRUE)
    resid2 <- (dat_i - g)^2
    sum2 <- as.numeric(resid2 %*% j)
    log_LH <- -(n / 2) * log(2 * pi * d) - sum2 / (2 * d)
    log_LH[is.na(log_LH)] <- -Inf
    max_log_LH <- max(log_LH)
    if (!is.finite(max_log_LH)) {
      g.star <- c(g.star, NA_real_)
      d.star <- c(d.star, NA_real_)
    } else {
      LH <- exp(log_LH - max_log_LH)
      w <- LH / sum(LH)
      g.star <- c(g.star, sum(g * w))
      d.star <- c(d.star, sum(d * w))
    }
  }
  adjust <- rbind(g.star, d.star)
  rownames(adjust) <- c("g.star", "d.star")
  adjust
}

env_fix <- new.env(parent = asNamespace("sva"))
env_fix$int.eprior <- int_eprior_lse
ComBat_fix <- sva::ComBat
environment(ComBat_fix) <- env_fix

invisible(capture.output(res_fix <- suppressMessages(ComBat_fix(dat, batch = batch, par.prior = FALSE))))
nan_fix <- sum(is.nan(res_fix))
nan_frac_fix <- nan_fix / length(res_fix)
all_finite_fix <- identical(dim(res_fix), dim(dat)) && all(is.finite(res_fix))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(nan_frac_bug == 1.0),
  metric_name = "nan_fraction_in_combat_output",
  expected_value = 0.0,
  actual_value = round(nan_frac_bug, 6),
  max_abs_diff = round(nan_frac_bug - nan_frac_fix, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(nan_frac_fix == 0.0 && all_finite_fix),
  workaround_value = round(nan_frac_fix, 6),
  details = list(
    sva_version = as.character(packageVersion("sva")),
    total_cells = length(res_bug),
    nan_cells_bug = nan_bug,
    nan_cells_batch2_n20_bug = sum(is.nan(res_bug[, batch == "B2"])),
    nan_cells_fix = nan_fix,
    all_finite_fix = all_finite_fix,
    fix_matrix_dim = dim(res_fix)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
