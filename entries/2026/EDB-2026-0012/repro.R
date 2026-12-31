suppressPackageStartupMessages({
  library(limma)
  library(jsonlite)
})

set.seed(12)
E <- matrix(rnorm(50 * 8, sd = 0.5), nrow = 50, ncol = 8)
rownames(E) <- paste0("G", seq_len(50))
design <- cbind(Intercept = 1, Trt = rep(c(0, 1), each = 4))
# Give top genes distinct logFCs and p-values so sort.by='p' != resort.by='logFC'
E[1:5, 5:8] <- E[1:5, 5:8] + c(2.0, 5.0, -3.5, 4.0, -2.5)
E[2, ] <- E[2, ] + rnorm(8, sd = 0.8)  # Higher logFC but higher variance than G1

fit <- treat(lmFit(E, design), lfc = 0.5)
tt_bug <- topTreat(fit, coef = 2, number = 10, sort.by = "p", resort.by = "logFC")
tt_fix <- tt_bug[order(tt_bug$logFC, decreasing = TRUE), , drop = FALSE]

is_sorted_bug <- !is.unsorted(-tt_bug$logFC)
is_sorted_fix <- !is.unsorted(-tt_fix$logFC)
order_mismatches <- sum(rownames(tt_bug) != rownames(tt_fix))

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(!is_sorted_bug && order_mismatches > 0),
  metric_name = "row_order_mismatches_vs_requested_resort_by",
  expected_value = 0L,
  actual_value = as.integer(order_mismatches),
  max_abs_diff = as.numeric(order_mismatches),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(is_sorted_fix),
  workaround_value = 0L,
  details = list(
    limma_version = as.character(packageVersion("limma")),
    bug_logfc_order = round(tt_bug$logFC, 3),
    workaround_logfc_order = round(tt_fix$logFC, 3),
    sorted_by_logfc_bug = is_sorted_bug
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
