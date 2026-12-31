suppressPackageStartupMessages({
  library(apeglm)
  library(jsonlite)
})

# Exact mirror-image negative-binomial count pair (+3 log2FC vs -3 log2FC across 6 vs 6 replicates)
Y <- rbind(
  UP   = c(rep(100L, 6L), rep(800L, 6L)),
  DOWN = c(rep(800L, 6L), rep(100L, 6L))
)
x <- cbind(1, rep(c(0, 1), each = 6L))
param <- c(0.5, 0.5)
offset <- matrix(0, nrow = 2L, ncol = 12L)

# Narrow empirical prior scale (within the 0.001..0.10 regime observed in real cohorts)
pc <- list(
  no.shrink = 1,
  prior.mean = 0,
  prior.scale = 0.05,
  prior.df = 1,
  prior.no.shrink.mean = 0,
  prior.no.shrink.scale = 15
)

# Bug: C++ negative-binomial routine ("nbinomCR", hardcoded default apeMethod in DESeq2::lfcShrink(type = "apeglm"))
# initializes C++ L-BFGS asymmetrically at rep(c(0.1, -0.1), length.out = ncol(x)) and discards out2.
fit_bug <- suppressWarnings(
  apeglm(Y = Y, x = x, log.lik = logLikNB, param = param, offset = offset,
         method = "nbinomCR", prior.control = pc)
)

# Workaround: method = "general" uses general R optim() without the unilateral C++ nbinomCppRoutine trap
fit_fix <- suppressWarnings(
  apeglm(Y = Y, x = x, log.lik = logLikNB, param = param, offset = offset,
         method = "general", prior.control = pc)
)

bug_up_lfc   <- unname(fit_bug$map[1L, 2L] / log(2))
bug_down_lfc <- unname(fit_bug$map[2L, 2L] / log(2))
bug_up_se    <- unname(fit_bug$sd[1L, 2L] / log(2))
bug_down_se  <- unname(fit_bug$sd[2L, 2L] / log(2))

fix_up_lfc   <- unname(fit_fix$map[1L, 2L] / log(2))
fix_down_lfc <- unname(fit_fix$map[2L, 2L] / log(2))
fix_up_se    <- unname(fit_fix$sd[1L, 2L] / log(2))
fix_down_se  <- unname(fit_fix$sd[2L, 2L] / log(2))

# Mirror expectation for the DOWN gene is -abs(UP) under symmetric prior.mean = 0
expected_down_lfc <- -abs(bug_up_lfc)
bug_asymmetry     <- abs(abs(bug_up_lfc) - abs(bug_down_lfc))
fix_asymmetry     <- abs(abs(fix_up_lfc) - abs(fix_down_lfc))

# Also sweep across prior scales 0.001..0.20 to document the asymmetry regime
sweep_scales <- c(0.001, 0.02, 0.05, 0.10, 0.20)
sweep_asym <- numeric(length(sweep_scales))
for (i in seq_along(sweep_scales)) {
  pc_i <- pc
  pc_i$prior.scale <- sweep_scales[i]
  fi <- suppressWarnings(
    apeglm(Y = Y, x = x, log.lik = logLikNB, param = param, offset = offset,
           method = "nbinomCR", prior.control = pc_i)
  )
  sweep_asym[i] <- round(abs(abs(fi$map[1L, 2L] / log(2)) - abs(fi$map[2L, 2L] / log(2))), 5)
}
names(sweep_asym) <- sprintf("scale_%g", sweep_scales)

reproduced <- isTRUE(
  bug_up_lfc >= 2.0 &&
  abs(bug_down_lfc) <= 0.1 &&
  bug_asymmetry >= 2.0
)
resolved <- isTRUE(
  fix_up_lfc >= 2.0 &&
  fix_down_lfc <= -2.0 &&
  fix_asymmetry <= 0.05
)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "mirror_down_log2fc",
  expected_value = round(expected_down_lfc, 5),
  actual_value = round(bug_down_lfc, 5),
  max_abs_diff = round(abs(expected_down_lfc - bug_down_lfc), 5),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = round(fix_down_lfc, 5),
  details = list(
    apeglm_version = as.character(packageVersion("apeglm")),
    prior_scale = pc$prior.scale,
    bug_up_log2fc = round(bug_up_lfc, 5),
    bug_down_log2fc = round(bug_down_lfc, 5),
    bug_up_se = round(bug_up_se, 5),
    bug_down_se = round(bug_down_se, 5),
    bug_mirror_asymmetry = round(bug_asymmetry, 5),
    fix_up_log2fc = round(fix_up_lfc, 5),
    fix_down_log2fc = round(fix_down_lfc, 5),
    fix_up_se = round(fix_up_se, 5),
    fix_down_se = round(fix_down_se, 5),
    fix_mirror_asymmetry = round(fix_asymmetry, 5),
    nbinomCR_asymmetry_by_scale = as.list(sweep_asym)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
