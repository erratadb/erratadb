suppressPackageStartupMessages({
  library(limma)
  library(jsonlite)
})

set.seed(2026)
# Balanced 4-cell additive design (~ 0 + grp + batch) with heterogeneous batch weights (Regime 3)
G <- 500L; N <- 16L
grp <- factor(rep(c("A", "B"), each = 8L))
batch_r1 <- factor(rep(c("R1", "R2"), times = 8L), levels = c("R1", "R2"))
batch_r2 <- relevel(batch_r1, ref = "R2")

# Batch R1 has 10x lower precision weight than R2 (e.g. noisy sequencing run)
w_samp <- ifelse(batch_r1 == "R1", 0.1, 1.0)
W <- matrix(rep(w_samp, each = G), nrow = G, ncol = N) * matrix(exp(rnorm(G * N, sd = 0.15)), G, N)
E <- matrix(rnorm(G * N), G, N) / sqrt(W)
# Inject true biological signal (+2.0) on genes 1..100
E[1:100, grp == "B"] <- E[1:100, grp == "B"] + 2.0

X1 <- model.matrix(~ 0 + grp + batch_r1)
X2 <- model.matrix(~ 0 + grp + batch_r2)
cm <- c(-1, 1, 0)

# Buggy post-hoc contrasts.fit() under two reference levels of the SAME batch factor
f1_bug <- eBayes(contrasts.fit(lmFit(E, X1, weights = W), cm))
f2_bug <- eBayes(contrasts.fit(lmFit(E, X2, weights = W), cm))

# Exact direct re-parameterization via contrastAsCoef() (works on all limma 3.x and 4.x)
dc1 <- contrastAsCoef(X1, contrast = cm, first = TRUE)
dc2 <- contrastAsCoef(X2, contrast = cm, first = TRUE)
f1_fix <- eBayes(lmFit(E, dc1$design, weights = W))
f2_fix <- eBayes(lmFit(E, dc2$design, weights = W))

max_t_diff_bug <- max(abs(f1_bug$t[, 1] - f2_bug$t[, 1]))
max_t_diff_fix <- max(abs(f1_fix$t[, 1] - f2_fix$t[, 1]))
sig_r1_bug <- sum(p.adjust(f1_bug$p.value[, 1], "BH") < 0.05)
sig_r2_bug <- sum(p.adjust(f2_bug$p.value[, 1], "BH") < 0.05)
sig_r1_fix <- sum(p.adjust(f1_fix$p.value[, 1], "BH") < 0.05)
sig_r2_fix <- sum(p.adjust(f2_fix$p.value[, 1], "BH") < 0.05)

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(max_t_diff_bug > 1.0 && abs(sig_r1_bug - sig_r2_bug) > 20),
  metric_name = "max_abs_t_stat_shift_on_batch_relevel",
  expected_value = 0.0,
  actual_value = round(max_t_diff_bug, 6),
  max_abs_diff = round(max_t_diff_bug, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(max_t_diff_fix < 1e-10 && sig_r1_fix == sig_r2_fix),
  workaround_value = signif(max_t_diff_fix, 4),
  details = list(
    limma_version = as.character(packageVersion("limma")),
    sig_genes_refR1_bug = sig_r1_bug,
    sig_genes_refR2_bug = sig_r2_bug,
    sig_genes_refR1_workaround = sig_r1_fix,
    sig_genes_refR2_workaround = sig_r2_fix,
    max_t_diff_bug = round(max_t_diff_bug, 6),
    max_t_diff_workaround = signif(max_t_diff_fix, 4)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
