import json
from pathlib import Path
import importlib.metadata
import numpy as np
import pandas as pd
from pydeseq2.dds import DeseqDataSet
from pydeseq2.ds import DeseqStats
from pydeseq2.default_inference import DefaultInference


def main():
    rng = np.random.default_rng(42)
    n_a, n_b, n_genes = 10, 10, 200
    n_samples = n_a + n_b
    disp = 0.1
    size_param = 1.0 / disp

    # Moderate true DEGs (log2FC = +1.0, low-moderate counts so prior scale collapse clearly over-shrinks them)
    # + 5 true DEGs with outlier spike (direct raw-count sign flip)
    # + 20 all-zero genes with single outlier spike -> new_all_zeroes_genes (SE == 0 prior collapse)
    true_lfc = np.zeros(n_genes)
    true_lfc[:15] = 1.0
    true_lfc[175:180] = 2.0

    base_mu = rng.uniform(15, 40, size=n_genes)
    base_mu[175:180] = 100.0
    base_mu[180:200] = 0.0

    counts = np.zeros((n_samples, n_genes), dtype=int)
    for i in range(n_samples):
        mu = base_mu if i < n_a else base_mu * (2.0 ** true_lfc)
        for g in range(n_genes):
            if mu[g] > 0:
                p = size_param / (size_param + mu[g])
                counts[i, g] = rng.negative_binomial(size_param, p)

    counts[0, 175:180] = 50000  # Outlier in A0 on true +2.0 DE genes
    counts[10, 180:200] = 500   # Single-sample spike on all-zero genes -> SE == 0

    samples = [f"A{i}" for i in range(n_a)] + [f"B{i}" for i in range(n_b)]
    genes = [f"G{g:03d}" for g in range(n_genes)]
    counts_df = pd.DataFrame(counts, index=samples, columns=genes)
    meta_df = pd.DataFrame({"condition": ["A"] * n_a + ["B"] * n_b}, index=samples)

    inf = DefaultInference(n_cpus=1)
    dds = DeseqDataSet(counts=counts_df, metadata=meta_df, design="~condition", refit_cooks=True, inference=inf, quiet=True)
    dds.deseq2()
    ds_bug = DeseqStats(dds, contrast=["condition", "B", "A"], inference=inf, quiet=True)
    ds_bug.summary()
    prior_bug = float(ds_bug._fit_prior_var(coeff_idx=1)) if hasattr(ds_bug, "_fit_prior_var") else float("nan")
    ds_bug.lfc_shrink(coeff="condition[T.B]")

    # Workaround: apply replaced counts and drop newly-zeroed all-zero genes before shrinkage
    replaced = counts_df.copy()
    if "replace_counts" in dds.layers:
        replaced.iloc[:, :] = dds.layers["replace_counts"]
    elif getattr(dds, "counts_to_refit", None) is not None and dds.counts_to_refit.shape[1] > 0:
        replaced.loc[:, dds.counts_to_refit.var_names] = dds.counts_to_refit.X
    if hasattr(dds, "new_all_zeroes_genes") and len(dds.new_all_zeroes_genes) > 0:
        replaced.loc[:, dds.new_all_zeroes_genes] = 0
    keep = replaced.sum(axis=0) > 0
    dds_fix = DeseqDataSet(counts=replaced.loc[:, keep], metadata=meta_df, design="~condition", refit_cooks=False, inference=inf, quiet=True)
    dds_fix.deseq2()
    ds_fix = DeseqStats(dds_fix, contrast=["condition", "B", "A"], inference=inf, quiet=True)
    ds_fix.summary()
    prior_fix = float(ds_fix._fit_prior_var(coeff_idx=1)) if hasattr(ds_fix, "_fit_prior_var") else float("nan")
    ds_fix.lfc_shrink(coeff="condition[T.B]")

    clean_de_genes = [f"G{g:03d}" for g in range(15)]
    med_bug_clean = float(ds_bug.results_df.loc[clean_de_genes, "log2FoldChange"].median())
    med_fix_clean = float(ds_fix.results_df.loc[clean_de_genes, "log2FoldChange"].median())
    outlier_bug = float(ds_bug.results_df.loc["G175", "log2FoldChange"])
    outlier_fix = float(ds_fix.results_df.loc["G175", "log2FoldChange"])
    diff_outlier = abs(outlier_fix - outlier_bug)

    prior_collapsed = bool(np.isfinite(prior_bug) and np.isfinite(prior_fix) and prior_bug < 1e-4 and prior_fix > 0.01)
    reproduced = bool(outlier_bug < -1.0 and outlier_fix > 1.2 and prior_collapsed and med_bug_clean < 0.05 and med_fix_clean > 0.7)

    out = {
        "schema_version": "1.0",
        "reproduced": reproduced,
        "metric_name": "refitted_gene_shrunk_lfc",
        "expected_value": round(outlier_fix, 6),
        "actual_value": round(outlier_bug, 6),
        "max_abs_diff": round(diff_outlier, 6),
        "workaround_tested": True,
        "discrepancy_resolved": bool(outlier_fix > 1.2 and med_fix_clean > 0.7 and prior_fix > 0.01),
        "workaround_value": round(outlier_fix, 6),
        "details": {
            "pydeseq2_version": importlib.metadata.version("pydeseq2"),
            "new_all_zeroes_count": int(len(getattr(dds, "new_all_zeroes_genes", []))),
            "prior_var_bug": round(prior_bug, 6) if np.isfinite(prior_bug) else None,
            "prior_scale_sd_bug": round(float(np.sqrt(prior_bug)), 6) if np.isfinite(prior_bug) and prior_bug >= 0 else None,
            "prior_var_workaround": round(prior_fix, 6) if np.isfinite(prior_fix) else None,
            "prior_scale_sd_workaround": round(float(np.sqrt(prior_fix)), 6) if np.isfinite(prior_fix) and prior_fix >= 0 else None,
            "median_clean_trueDE_shrunk_lfc_bug": round(med_bug_clean, 6),
            "median_clean_trueDE_shrunk_lfc_workaround": round(med_fix_clean, 6),
            "refitted_G175_lfc_bug": round(outlier_bug, 6),
            "refitted_G175_lfc_workaround": round(outlier_fix, 6),
        },
    }

    Path("/tmp/work").mkdir(parents=True, exist_ok=True)
    Path("/tmp/work/result.json").write_text(json.dumps(out, indent=2))
    print("\n---ERRATADB_RESULT_JSON_BEGIN---")
    print(json.dumps(out))
    print("---ERRATADB_RESULT_JSON_END---")


if __name__ == "__main__":
    main()
