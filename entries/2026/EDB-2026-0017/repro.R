suppressPackageStartupMessages({
  library(lmQCM)
  library(jsonlite)
})

# 10-node graph with two overlapping cliques {1..5} and {5..10} sharing hub gene 5.
# Only two local-maximal seed edges exist: (1,2) weight 0.95 and (5,6) weight 0.88.
W <- matrix(0, 10, 10)
W[1:4, 1:4] <- 0.90; W[1, 2] <- W[2, 1] <- 0.95
W[5, 1:4] <- W[1:4, 5] <- 0.84          # Hub 5 absorbed into Module 1
W[5:10, 5:10] <- 0.78; W[6, 7:10] <- W[7:10, 6] <- 0.82
W[5, 6] <- W[6, 5] <- 0.88              # Local-maximal seed for Module 2
diag(W) <- 0

# Stock lmQCM (vertex coverage)
c_bug <- localMaximumQCM(W, gamma = 0.55, t = 1, lambda = 1)
n_bug <- length(c_bug)

# Algorithm 1 Line 3 edge-coverage workaround (retaining Step 1 mutual local-maximal edge filter)
localMaximumQCM_edge <- function(cMatrix, gamma = 0.55, t = 1, lambda = 1) {
  n <- nrow(cMatrix)
  maxV <- apply(cMatrix, 1, max)
  maxInd <- apply(cMatrix, 1, which.max)
  lm.ind <- which(maxV == vapply(maxInd, function(x) max(cMatrix[x, ]), numeric(1)))
  if (length(lm.ind) == 0L) return(list())
  maxEdges <- cbind(maxInd[lm.ind], lm.ind)
  maxV <- maxV[lm.ind]
  ord <- order(maxV, decreasing = TRUE)
  maxV <- maxV[ord]; maxEdges <- maxEdges[ord, , drop = FALSE]
  cutoff <- gamma * maxV[1]
  C <- list()
  for (i in seq_along(maxV)) {
    if (maxV[i] < cutoff) break
    u <- maxEdges[i, 1]; v <- maxEdges[i, 2]
    in_same <- length(C) > 0L && any(vapply(C, function(m) (u %in% m) && (v %in% m), logical(1)))
    if (in_same) next
    newCluster <- c(u, v)
    density <- maxV[i]
    remainInd <- setdiff(seq_len(n), newCluster)
    while (length(remainInd) > 0L) {
      subM <- cMatrix[newCluster, remainInd, drop = FALSE]
      contrib <- colSums(subM) / length(newCluster)
      best_k <- which.max(contrib)
      best_v <- contrib[best_k]
      node_add <- remainInd[best_k]
      k <- length(newCluster)
      new_density <- (density * k * (k - 1) / 2 + best_v * k) / ((k + 1) * k / 2)
      thresh <- (1 - 1 / (2 * lambda * (k + t))) * density
      if (best_v >= thresh) {
        newCluster <- c(newCluster, node_add)
        density <- new_density
        remainInd <- setdiff(remainInd, node_add)
      } else {
        break
      }
    }
    C[[length(C) + 1L]] <- sort(newCluster)
  }
  C
}

c_fix <- localMaximumQCM_edge(W, gamma = 0.55, t = 1, lambda = 1)
n_fix <- length(c_fix)
expected_m1 <- 1:5
expected_m2 <- 5:10
bug_only_m1 <- (n_bug == 1L) && identical(sort(as.integer(c_bug[[1]])), expected_m1)
fix_exact_both <- (n_fix == 2L) &&
  identical(sort(as.integer(c_fix[[1]])), expected_m1) &&
  identical(sort(as.integer(c_fix[[2]])), expected_m2)

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(bug_only_m1 && fix_exact_both),
  metric_name = "recovered_overlapping_modules",
  expected_value = 2L,
  actual_value = as.integer(n_bug),
  max_abs_diff = as.numeric(abs(n_fix - n_bug)),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(fix_exact_both),
  workaround_value = as.integer(n_fix),
  details = list(
    lmQCM_version = as.character(packageVersion("lmQCM")),
    stock_modules_count = n_bug,
    edge_coverage_modules_count = n_fix,
    stock_module_1 = sort(as.integer(c_bug[[1]])),
    edge_module_1 = sort(as.integer(c_fix[[1]])),
    edge_module_2 = sort(as.integer(c_fix[[2]])),
    exact_expected_modules_recovered = isTRUE(fix_exact_both)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
