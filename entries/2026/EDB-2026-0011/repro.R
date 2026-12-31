suppressPackageStartupMessages({
  library(limma)
  library(jsonlite)
})

set.seed(7)
n <- 2000L
df1 <- sample(c(16, 18, 20), n, replace = TRUE)
x <- rf(n, df1 = df1, df2 = 25)
x[1:16] <- x[1:16] * 12

# 1. Stock limma::fitFDistUnequalDF1(robust = TRUE) reuses stale pass-1 FStat/RightP
fit_bug <- fitFDistUnequalDF1(x, df1 = df1, robust = TRUE)

has_span_arg <- "span" %in% names(formals(limma::fitFDistUnequalDF1))

# 2. Genuine paired patched fitFDistUnequalDF1 (exact PATCH-001 pass-2 FStat/RightP recomputation + span forwarding)
fitFDistUnequalDF1_fix <- function(x, df1, covariate = NULL, span = NULL, robust = FALSE, prior.weights = NULL) {
  call_step <- function(pw) {
    if (has_span_arg) {
      limma::fitFDistUnequalDF1(x = x, df1 = df1, covariate = covariate, span = span, robust = FALSE, prior.weights = pw)
    } else {
      limma::fitFDistUnequalDF1(x = x, df1 = df1, covariate = covariate, robust = FALSE, prior.weights = pw)
    }
  }
  out1 <- call_step(prior.weights)
  if (!robust) return(out1)
  n_loc <- length(x)
  s20 <- out1$scale
  df2 <- out1$df2
  if (is.na(df2)) return(out1)
  FStat <- x / s20
  RightP <- pf(FStat, df1 = df1, df2 = df2, lower.tail = FALSE)
  LeftP <- 1 - RightP
  if (min(LeftP) < 0.001) {
    ii <- (LeftP < 0.001)
    LeftP[ii] <- pf(FStat[ii], df1 = df1[ii], df2 = df2, lower.tail = TRUE)
  }
  TwoSidedP <- 2 * pmin(LeftP, RightP)
  FDR <- p.adjust(TwoSidedP, method = "BH")
  FDR[FDR > 0.3] <- 1
  if (identical(min(FDR), 1)) return(list(scale = s20, df2 = df2))

  outpw <- call_step(FDR)
  s20 <- outpw$scale
  df2 <- outpw$df2

  # Recompute F-statistics and right-tail probabilities under pass-2 robust estimates (PATCH-001)
  FStat <- x / s20
  RightP <- pf(FStat, df1 = df1, df2 = df2, lower.tail = FALSE)

  r <- rank(FStat)
  UniformP <- (n_loc - r + 0.5) / n_loc
  ProbNotOutlier <- pmin(RightP / UniformP, 1)
  if (identical(min(ProbNotOutlier), 1)) return(outpw)
  i_min <- which.min(RightP)
  minRightP <- RightP[i_min]
  if (identical(minRightP, 0)) {
    df2.outlier <- 0
    df2.shrunk <- ProbNotOutlier * df2
  } else {
    df2.outlier <- log(0.5) / log(minRightP) * df2
    NewLogRightP <- pf(FStat[i_min], df1 = df1[i_min], df2 = df2.outlier, lower.tail = FALSE, log.p = TRUE)
    df2.outlier <- log(0.5) / NewLogRightP * df2.outlier
    df2.shrunk <- ProbNotOutlier * df2 + (1 - ProbNotOutlier) * df2.outlier
  }
  o <- order(RightP)
  df2.ordered <- df2.shrunk[o]
  m <- cumsum(df2.ordered) / seq_len(n_loc)
  imin <- which.min(m)
  df2.ordered[1:imin] <- m[imin]
  df2.shrunk[o] <- cummax(df2.ordered)
  list(scale = s20, df2 = df2, df2.outlier = df2.outlier, df2.shrunk = df2.shrunk)
}

fit_fix <- fitFDistUnequalDF1_fix(x, df1 = df1, robust = TRUE)

# 3. Independent Step-2 reference invariant check on pass-2 scale/df2
ref_df2_shrunk <- function(x_vec, df1_vec, scale_vec, df2_val) {
  n_loc <- length(x_vec)
  FStat2 <- x_vec / scale_vec
  RightP2 <- pf(FStat2, df1 = df1_vec, df2 = df2_val, lower.tail = FALSE)
  UniformP2 <- (n_loc - rank(FStat2) + 0.5) / n_loc
  pno2 <- pmin(RightP2 / UniformP2, 1)
  i_min <- which.min(RightP2)
  df2_out_ref <- log(0.5) / log(RightP2[i_min]) * df2_val
  df2_out_ref <- log(0.5) / pf(FStat2[i_min], df1 = df1_vec[i_min], df2 = df2_out_ref, lower.tail = FALSE, log.p = TRUE) * df2_out_ref
  df2_shr_ref <- pno2 * df2_val + (1 - pno2) * df2_out_ref
  o <- order(RightP2)
  dfo <- df2_shr_ref[o]
  m <- cumsum(dfo) / seq_len(n_loc)
  dfo[1:which.min(m)] <- m[which.min(m)]
  df2_shr_ref[o] <- cummax(dfo)
  df2_shr_ref
}

df2_shr_ref <- ref_df2_shrunk(x, df1, fit_fix$scale, fit_fix$df2)
err_bug <- max(abs(fit_bug$df2.shrunk - df2_shr_ref))
err_fix <- max(abs(fit_fix$df2.shrunk - df2_shr_ref))

# 4. Trended covariate fixture (independently tests stale pass-1 RightP under covariate trend;
#    only checks custom span forwarding against an independent 2-step refit when limma >= 3.64 exposes span)
covar <- seq(1, 10, length.out = n)
x_tr <- x * exp(0.8 * sin(2 * covar))
custom_span <- 0.2
span_scale_err_bug <- NULL
span_scale_err_fix <- NULL

if (has_span_arg) {
  out1_sp <- limma::fitFDistUnequalDF1(x_tr, df1 = df1, covariate = covar, span = custom_span, robust = FALSE)
  fs1 <- x_tr / out1_sp$scale
  rp1 <- pf(fs1, df1 = df1, df2 = out1_sp$df2, lower.tail = FALSE)
  lp1 <- 1 - rp1
  if (min(lp1) < 0.001) {
    ii <- lp1 < 0.001
    lp1[ii] <- pf(fs1[ii], df1 = df1[ii], df2 = out1_sp$df2, lower.tail = TRUE)
  }
  fdr1 <- p.adjust(2 * pmin(lp1, rp1), method = "BH")
  fdr1[fdr1 > 0.3] <- 1
  out2_sp_ref <- limma::fitFDistUnequalDF1(x_tr, df1 = df1, covariate = covar, span = custom_span, robust = FALSE, prior.weights = fdr1)

  fit_tr_bug <- fitFDistUnequalDF1(x_tr, df1 = df1, covariate = covar, span = custom_span, robust = TRUE)
  fit_tr_fix <- fitFDistUnequalDF1_fix(x_tr, df1 = df1, covariate = covar, span = custom_span, robust = TRUE)
  span_scale_err_bug <- max(abs(fit_tr_bug$scale - out2_sp_ref$scale))
  span_scale_err_fix <- max(abs(fit_tr_fix$scale - out2_sp_ref$scale))
} else {
  fit_tr_bug <- fitFDistUnequalDF1(x_tr, df1 = df1, covariate = covar, robust = TRUE)
  fit_tr_fix <- fitFDistUnequalDF1_fix(x_tr, df1 = df1, covariate = covar, robust = TRUE)
}
df2_shr_tr_ref <- ref_df2_shrunk(x_tr, df1, fit_tr_fix$scale, fit_tr_fix$df2)
err_tr_bug <- max(abs(fit_tr_bug$df2.shrunk - df2_shr_tr_ref))
err_tr_fix <- max(abs(fit_tr_fix$df2.shrunk - df2_shr_tr_ref))

repro_ok <- isTRUE(err_bug > 1.0 && err_tr_bug > 1.0)
resolved_ok <- isTRUE(err_fix < 1e-12 && err_tr_fix < 1e-12)
if (has_span_arg) {
  repro_ok <- isTRUE(repro_ok && span_scale_err_bug > 1e-6)
  resolved_ok <- isTRUE(resolved_ok && span_scale_err_fix < 1e-12)
}

out <- list(
  schema_version = "1.0",
  reproduced = repro_ok,
  metric_name = "max_abs_df2_shrunk_error_vs_pass2_exact",
  expected_value = 0.0,
  actual_value = round(err_bug, 6),
  max_abs_diff = round(err_bug - err_fix, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved_ok,
  workaround_value = signif(max(err_fix, err_tr_fix), 6),
  details = list(
    limma_version = as.character(packageVersion("limma")),
    span_arg_available = has_span_arg,
    step2_df2 = round(fit_bug$df2, 4),
    max_abs_df2_shrunk_err_bug = round(err_bug, 6),
    max_abs_df2_shrunk_err_fix = signif(err_fix, 6),
    covariate_trend_df2_shrunk_err_bug = round(err_tr_bug, 6),
    covariate_trend_df2_shrunk_err_fix = signif(err_tr_fix, 6),
    span_scale_err_bug = if (is.null(span_scale_err_bug)) NULL else round(span_scale_err_bug, 6),
    span_scale_err_fix = if (is.null(span_scale_err_fix)) NULL else signif(span_scale_err_fix, 6),
    outlier1_df2_shrunk_bug = round(fit_bug$df2.shrunk[1], 4),
    outlier1_df2_shrunk_fix = round(fit_fix$df2.shrunk[1], 4),
    n_shrunk_bug = sum(fit_bug$df2.shrunk < fit_bug$df2),
    n_shrunk_fix = sum(fit_fix$df2.shrunk < fit_fix$df2)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
