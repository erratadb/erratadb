suppressPackageStartupMessages({
  library(sva)
  library(jsonlite)
})

set.seed(123)
G <- 200L; n1 <- 30L; n2 <- 20L
mat <- matrix(rnbinom(G * (n1 + n2), mu = 1000, size = 5), nrow = G)
rownames(mat) <- paste0("g", seq_len(G))
colnames(mat) <- paste0("S", seq_len(n1 + n2))
# Skewed batch-group gene that triggers NB tail extrapolation past INT_MAX
mat[2, ] <- c(rnbinom(n1, mu = 2e6, size = 10), rnbinom(10, mu = 5, size = 5), rnbinom(10, mu = 2e6, size = 10))
batch <- factor(c(rep("B1", n1), rep("B2", n2)))
group <- factor(c(rep("N", n1), rep("N", 10), rep("T", 10)))

invisible(capture.output(adj <- ComBat_seq(mat, batch = batch, group = group)))
max_raw <- max(mat[2, ])
max_adj <- max(adj[2, ])
n_gt_intmax <- sum(adj > .Machine$integer.max, na.rm = TRUE)
suppressWarnings(n_int_na <- sum(is.na(as.integer(adj))))

# Verify workaround guard catches the overflow cleanly before silent downstream corruption
guard_caught <- tryCatch({
  if (!all(is.finite(adj)) || any(adj > .Machine$integer.max, na.rm = TRUE)) {
    stop("ComBat_seq > INT_MAX overflow detected before as.integer()!")
  }
  FALSE
}, error = function(e) TRUE)

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(n_gt_intmax > 0 && n_int_na > 0),
  metric_name = "max_adjusted_count_vs_intmax",
  expected_value = as.numeric(.Machine$integer.max),
  actual_value = as.numeric(max_adj),
  max_abs_diff = as.numeric(max(0, max_adj - .Machine$integer.max)),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(guard_caught),
  workaround_value = "overflow_blocked_by_guard",
  details = list(
    sva_version = as.character(packageVersion("sva")),
    raw_row2_max = max_raw,
    adj_row2_max = max_adj,
    int_max = .Machine$integer.max,
    cells_gt_intmax = n_gt_intmax,
    as_integer_na_count = n_int_na,
    guard_caught_overflow = guard_caught
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
