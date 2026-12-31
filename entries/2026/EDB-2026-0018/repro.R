suppressPackageStartupMessages({
  library(DESeq2)
  library(apeglm)
  library(jsonlite)
})

set.seed(42)
n_per_grp <- 8L   # >= minReplicatesForReplace (default = 7)
n_genes   <- 400L
n_de      <- 120L # 60 symmetric UP (+3 log2FC), 60 symmetric DOWN (-3 log2FC)

group <- factor(rep(c("ctrl", "trt"), each = n_per_grp), levels = c("ctrl", "trt"))
colData <- data.frame(group = group, row.names = paste0("S", seq_len(2L * n_per_grp)))

mu_base <- rep(200, n_genes)
lfc_true <- c(rep(3.0, n_de / 2L), rep(-3.0, n_de / 2L), rep(0.0, n_genes - n_de))
cts <- matrix(0L, nrow = n_genes, ncol = 2L * n_per_grp,
              dimnames = list(paste0("gene_", seq_len(n_genes)), rownames(colData)))
for (i in seq_len(n_genes)) {
  mu_ctrl <- mu_base[i]
  mu_trt  <- mu_base[i] * (2 ^ lfc_true[i])
  cts[i, seq_len(n_per_grp)]             <- as.integer(rnbinom(n_per_grp, mu = mu_ctrl, size = 1 / 0.45))
  cts[i, n_per_grp + seq_len(n_per_grp)] <- as.integer(rnbinom(n_per_grp, mu = mu_trt,  size = 1 / 0.45))
}
storage.mode(cts) <- "integer"

# Inject ONE sparse outlier gene (row 400): 0 everywhere except one sample = 10,000.
# DESeq() replaces the Cook's outlier with trimmed mean 0 across all samples -> single nowZero (lfcSE == 0) row.
cts[n_genes, ] <- 0L
cts[n_genes, 1L] <- 10000L

dds <- DESeqDataSetFromMatrix(countData = cts, colData = colData, design = ~ group)
dds <- suppressMessages(DESeq(dds, quiet = TRUE))

res_mle <- results(dds, name = "group_trt_vs_ctrl")
se0 <- !is.na(res_mle$lfcSE) & (res_mle$lfcSE == 0)

# Unpatched apeglm shrinkage on replaced counts (reproduces even with useReplaced = TRUE)
dds_rep <- dds
if ("replaceCounts" %in% assayNames(dds_rep)) {
  counts(dds_rep) <- counts(dds, replaced = TRUE)
}
res_bug <- suppressMessages(suppressWarnings(
  lfcShrink(dds_rep, coef = "group_trt_vs_ctrl", res = res_mle, type = "apeglm", quiet = TRUE)
))

# Workaround: mask log2FoldChange and lfcSE on rows with lfcSE == 0 before apeglm
res_pat_in <- res_mle
res_pat_in$log2FoldChange[se0] <- NA_real_
res_pat_in$lfcSE[se0] <- NA_real_
res_fix <- suppressMessages(suppressWarnings(
  lfcShrink(dds_rep, coef = "group_trt_vs_ctrl", res = res_pat_in, type = "apeglm", quiet = TRUE)
))

bug_scale <- unname(priorInfo(res_bug)$prior.control$prior.scale)
fix_scale <- unname(priorInfo(res_fix)$prior.control$prior.scale)
collapse_ratio <- fix_scale / max(bug_scale, 1e-12)

dn_idx <- (n_de / 2L + 1L):n_de
up_idx <- seq_len(n_de / 2L)
bug_dn_degs <- sum(!is.na(res_bug$padj[dn_idx]) & res_bug$padj[dn_idx] < 0.05 & abs(res_bug$log2FoldChange[dn_idx]) >= 1)
fix_dn_degs <- sum(!is.na(res_fix$padj[dn_idx]) & res_fix$padj[dn_idx] < 0.05 & abs(res_fix$log2FoldChange[dn_idx]) >= 1)
bug_up_degs <- sum(!is.na(res_bug$padj[up_idx]) & res_bug$padj[up_idx] < 0.05 & abs(res_bug$log2FoldChange[up_idx]) >= 1)
fix_up_degs <- sum(!is.na(res_fix$padj[up_idx]) & res_fix$padj[up_idx] < 0.05 & abs(res_fix$log2FoldChange[up_idx]) >= 1)
bug_dn_crushed <- sum(!is.na(res_bug$padj[dn_idx]) & res_bug$padj[dn_idx] < 0.05 & abs(res_bug$log2FoldChange[dn_idx]) < 1e-3)
fix_dn_crushed <- sum(!is.na(res_fix$padj[dn_idx]) & res_fix$padj[dn_idx] < 0.05 & abs(res_fix$log2FoldChange[dn_idx]) < 1e-3)
lfcse_floor_hits <- sum(!is.na(res_bug$padj) & res_bug$padj < 0.05 & !is.na(res_bug$lfcSE) & res_bug$lfcSE >= 0.00144 & res_bug$lfcSE <= 0.00146)

reproduced <- isTRUE(sum(se0) >= 1L && bug_scale <= 0.005 && fix_scale >= 0.5 && collapse_ratio >= 100 && bug_dn_crushed >= 10L)
resolved <- isTRUE(fix_scale >= 0.5 && fix_dn_crushed == 0L && fix_dn_degs > bug_dn_degs)

out <- list(
  schema_version = "1.0",
  reproduced = reproduced,
  metric_name = "apeglm_prior_scale",
  expected_value = round(fix_scale, 6),
  actual_value = round(bug_scale, 6),
  max_abs_diff = round(abs(fix_scale - bug_scale), 6),
  workaround_tested = TRUE,
  discrepancy_resolved = resolved,
  workaround_value = round(fix_scale, 6),
  details = list(
    deseq2_version = as.character(packageVersion("DESeq2")),
    apeglm_version = as.character(packageVersion("apeglm")),
    zero_se_rows = sum(se0),
    bug_prior_scale = round(bug_scale, 6),
    fix_prior_scale = round(fix_scale, 6),
    collapse_ratio = round(collapse_ratio, 2),
    bug_up_degs = bug_up_degs,
    bug_down_degs = bug_dn_degs,
    fix_up_degs = fix_up_degs,
    fix_down_degs = fix_dn_degs,
    bug_down_crushed_lt_1e3 = bug_dn_crushed,
    fix_down_crushed_lt_1e3 = fix_dn_crushed,
    lfcse_001443_hits = lfcse_floor_hits
  )
)

dir.create("/tmp/work", showWarnings = FALSE, recursive = TRUE)
write_json(out, "/tmp/work/result.json", auto_unbox = TRUE, pretty = TRUE)
cat("\n---ERRATADB_RESULT_JSON_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE), "\n")
cat("---ERRATADB_RESULT_JSON_END---\n")
