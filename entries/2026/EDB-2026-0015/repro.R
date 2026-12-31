suppressPackageStartupMessages({
  library(edgeR)
  library(jsonlite)
})

set.seed(42)
cnt <- matrix(rnbinom(100 * 20, mu = 500, size = 1 / 0.05), nrow = 100, ncol = 20)
cnt[1, 1] <- 500000  # Extreme single-sample outlier on null gene 1
grp <- factor(rep(c("A", "B"), each = 10))
des <- model.matrix(~ grp)

y <- calcNormFactors(DGEList(counts = cnt, group = grp))
y_rob <- estimateGLMRobustDisp(y, des)
fit_rob <- glmFit(y_rob, des)
pfc_bug <- predFC(y_rob, des)
pfc_fix <- predFC(y_rob, des, weights = y_rob$weights)

glm_lfc1 <- unname(fit_rob$coefficients[1, 2] / log(2))
bug_lfc1 <- unname(pfc_bug[1, 2])
fix_lfc1 <- unname(pfc_fix[1, 2])
err_bug <- abs(bug_lfc1 - glm_lfc1)
err_fix <- max(abs(pfc_fix - fit_rob$coefficients / log(2)))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(err_bug > 4.0),
  metric_name = "gene1_predFC_abs_error_log2",
  expected_value = round(glm_lfc1, 6),
  actual_value = round(bug_lfc1, 6),
  max_abs_diff = round(err_bug, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(err_fix < 0.05),
  workaround_value = round(fix_lfc1, 6),
  details = list(
    edgeR_version = as.character(packageVersion("edgeR")),
    gene1_outlier_weight = round(unname(y_rob$weights[1, 1]), 6),
    glmFit_logFC = round(glm_lfc1, 6),
    predFC_default_logFC = round(bug_lfc1, 6),
    predFC_explicit_weights_logFC = round(fix_lfc1, 6),
    workaround_max_diff_vs_glmFit = round(err_fix, 6)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
