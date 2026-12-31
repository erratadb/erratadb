suppressPackageStartupMessages({
  library(sva)
  library(jsonlite)
})

set.seed(42)
G <- 80L; nb <- 150L
m <- matrix(rnbinom(G * nb, mu = 500, size = 5), nrow = G)
mu <- matrix(500, nrow = G, ncol = nb)
gam <- rnorm(G, 0, 0.25)
phi <- rep(0.2, G)

# Exact PATCH-001 (sva_02_monte_carlo_int_nb_logsumexp.patch) replacement of sva:::monte_carlo_int_NB
monte_carlo_int_NB_fix <- function(dat, mu, gamma, phi, gene.subset.n) {
  weights <- pos_res <- list()
  for (i in 1:nrow(dat)) {
    m_i <- mu[-i, !is.na(dat[i, ])]
    x <- dat[i, !is.na(dat[i, ])]
    gamma_sub <- gamma[-i]
    phi_sub <- phi[-i]
    if (!is.null(gene.subset.n) & is.numeric(gene.subset.n) & length(gene.subset.n) == 1) {
      mcint_ind <- sample(1:(nrow(dat) - 1), gene.subset.n, replace = FALSE)
      m_i <- m_i[mcint_ind, ]
      gamma_sub <- gamma_sub[mcint_ind]
      phi_sub <- phi_sub[mcint_ind]
      G_sub <- gene.subset.n
    } else {
      G_sub <- nrow(dat) - 1
    }
    log_LH <- sapply(1:G_sub, function(j) {
      sum(dnbinom(x, mu = m_i[j, ], size = 1 / phi_sub[j], log = TRUE))
    })
    log_LH[is.na(log_LH)] <- -Inf
    max_log_LH <- suppressWarnings(max(log_LH))
    if (!is.finite(max_log_LH)) {
      pos_res[[i]] <- c(gamma.star = as.numeric(gamma[i]), phi.star = as.numeric(phi[i]))
      weights[[i]] <- as.matrix(rep(NA_real_, G_sub))
    } else {
      LH <- exp(log_LH - max_log_LH)
      w_norm <- LH / sum(LH)
      nz <- w_norm > 0
      pos_res[[i]] <- c(
        gamma.star = sum(gamma_sub[nz] * w_norm[nz]),
        phi.star = sum(phi_sub[nz] * w_norm[nz])
      )
      weights[[i]] <- as.matrix(w_norm)
    }
  }
  pos_res <- do.call(rbind, pos_res)
  weights <- do.call(cbind, weights)
  list(gamma_star = pos_res[, "gamma.star"], phi_star = pos_res[, "phi.star"], weights = weights)
}

# Paired run with identical RNG state, identical inputs, and identical gene.subset.n = 40
set.seed(123)
invisible(capture.output(mc_bug <- sva:::monte_carlo_int_NB(m, mu, gam, phi, gene.subset.n = 40L)))
unshrunk_frac_bug <- mean(mc_bug$gamma_star == gam)

set.seed(123)
invisible(capture.output(mc_fix <- monte_carlo_int_NB_fix(m, mu, gam, phi, gene.subset.n = 40L)))
unshrunk_frac_fix <- mean(mc_fix$gamma_star == gam)

out <- list(
  schema_version = "1.0",
  reproduced = isTRUE(unshrunk_frac_bug > 0.9),
  metric_name = "fraction_genes_silently_unshrunk_at_n150",
  expected_value = 0.0,
  actual_value = round(unshrunk_frac_bug, 6),
  max_abs_diff = round(unshrunk_frac_bug - unshrunk_frac_fix, 6),
  workaround_tested = TRUE,
  discrepancy_resolved = isTRUE(
    unshrunk_frac_fix == 0.0 &&
    all(is.finite(mc_fix$gamma_star)) &&
    all(is.finite(mc_fix$phi_star)) &&
    all(is.finite(mc_fix$weights))
  ),
  workaround_value = round(unshrunk_frac_fix, 6),
  details = list(
    sva_version = as.character(packageVersion("sva")),
    batch_size = nb,
    gene_subset_n = 40L,
    unshrunk_fraction_bug = round(unshrunk_frac_bug, 6),
    unshrunk_fraction_lse_workaround = round(unshrunk_frac_fix, 6),
    max_abs_shrinkage_shift = round(max(abs(mc_fix$gamma_star - gam)), 6)
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
