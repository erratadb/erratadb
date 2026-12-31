suppressPackageStartupMessages({
  library(limma)
  library(jsonlite)
})

# Exact analytical 6-sample 3-group ANOVA example:
# Group A has low precision weight 0.01, Groups B and C have weight 1.0.
# True moderated F = 101.0; shared unweighted cov.coefficients yields F = 2.0 (50x distortion).
g6 <- factor(rep(LETTERS[1:3], each = 2L))
X6 <- model.matrix(~ 0 + g6)
colnames(X6) <- LETTERS[1:3]
w6 <- rep(c(0.01, 1.0, 1.0), each = 2L)
z6 <- rep(c(0, sqrt(50.5), -sqrt(50.5)), each = 2L) + rep(c(-1, 1), 3L) / sqrt(2 * w6)
Y6 <- matrix(rep(z6, each = 20L), nrow = 20L)
W6 <- matrix(rep(w6, each = 20L), nrow = 20L)
C_a <- cbind(B.A = c(-1, 1, 0), C.A = c(-1, 0, 1))
C_b <- cbind(A.B = c(1, -1, 0), C.B = c(0, -1, 1))

fit_base <- lmFit(Y6, X6, weights = W6)
fa_bug <- eBayes(contrasts.fit(fit_base, C_a))
fb_bug <- eBayes(contrasts.fit(fit_base, C_b))

# Exact per-gene weighted Wald F workaround
exact_F_one <- function(y, X, w, C, s2_post) {
  Xw <- X * sqrt(w); yw <- y * sqrt(w)
  qrX <- qr(Xw)
  beta <- qr.coef(qrX, yw)
  Rinv <- backsolve(qr.R(qrX), diag(qrX$rank))
  A <- t(Rinv) %*% C
  gamma <- as.vector(crossprod(C, beta))
  sv <- svd(crossprod(A))
  keep <- sv$d > max(sv$d) * 1e-10
  Q <- sum((crossprod(sv$u[, keep, drop = FALSE], gamma)^2) / sv$d[keep])
  (Q / sum(keep)) / s2_post
}

F_bug_a <- unname(fa_bug$F[1])
F_bug_b <- unname(fb_bug$F[1])
F_fix_a <- exact_F_one(Y6[1, ], X6, W6[1, ], C_a, fa_bug$s2.post[1])
F_fix_b <- exact_F_one(Y6[1, ], X6, W6[1, ], C_b, fa_bug$s2.post[1])

diff_vs_truth <- abs(F_fix_a - F_bug_a)
basis_diff_bug <- abs(F_bug_a - F_bug_b)
basis_diff_fix <- abs(F_fix_a - F_fix_b)

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(diff_vs_truth > 50.0 && basis_diff_bug > 50.0),
  metric_name = "analytical_moderated_F",
  expected_value = round(F_fix_a, 6),
  actual_value = round(F_bug_a, 6),
  max_abs_diff = round(diff_vs_truth, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(abs(F_fix_a - 101.0) < 1e-6 && basis_diff_fix < 1e-10),
  workaround_value = round(F_fix_a, 6),
  details = list(
    limma_version = as.character(packageVersion("limma")),
    F_bug_basis_BA_CA = round(F_bug_a, 6),
    F_bug_basis_AB_CB = round(F_bug_b, 6),
    F_exact_basis_BA_CA = round(F_fix_a, 6),
    F_exact_basis_AB_CB = round(F_fix_b, 6),
    subspace_invariance_error_bug = round(basis_diff_bug, 6),
    subspace_invariance_error_workaround = signif(basis_diff_fix, 4)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
