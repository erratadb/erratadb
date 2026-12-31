# ErrataDB Runtime Hotfix for EDB-2026-0001 (DESeq2::lfcShrink)
# Non-mutating safe_lfcShrink() wrapper that pairs Cook-replaced counts
# with Cook-replaced dispersions and masks replaced all-zero rows (lfcSE == 0)
# before invoking apeglm or normal shrinkage.
#
# Usage:
#   source("EDB-2026-0001-PATCH-001.R")
#   res <- safe_lfcShrink(dds, coef = 2, type = "apeglm")
#   res <- safe_lfcShrink(dds, contrast = c("condition", "treated", "control"), type = "normal")

safe_lfcShrink <- function(dds, coef = NULL, contrast = NULL, res = NULL, type = "apeglm", ...) {
  dds_use <- dds
  if ("replaceCounts" %in% SummarizedExperiment::assayNames(dds_use) &&
      isTRUE(any(S4Vectors::mcols(dds_use)$replace, na.rm = TRUE))) {
    SummarizedExperiment::assays(dds_use)[["counts"]] <-
      SummarizedExperiment::assays(dds_use)[["replaceCounts"]]
  }
  if (is.null(res)) {
    if (!is.null(coef)) {
      coef_name <- if (is.character(coef)) coef else DESeq2::resultsNames(dds_use)[coef]
      res <- DESeq2::results(dds_use, name = coef_name)
    } else if (!is.null(contrast)) {
      res <- DESeq2::results(dds_use, contrast = contrast)
    } else {
      stop("Provide either coef or contrast (or precomputed res).")
    }
  }
  # Also guard against apeglm prior-scale collapse when an outlier-replaced row becomes all-zero (lfcSE == 0):
  zero_se <- !is.na(res$lfcSE) & res$lfcSE == 0
  if (any(zero_se)) {
    res$log2FoldChange[zero_se] <- NA_real_
    res$lfcSE[zero_se] <- NA_real_
  }
  args <- list(dds = dds_use, res = res, type = type, ...)
  if (!is.null(coef)) args$coef <- coef
  if (!is.null(contrast)) args$contrast <- contrast
  do.call(DESeq2::lfcShrink, args)
}
