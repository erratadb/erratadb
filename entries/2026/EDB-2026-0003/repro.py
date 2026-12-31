import json
from pathlib import Path
import importlib.metadata
import numpy as np
import pandas as pd
from scipy.stats import norm
from pydeseq2.dds import DeseqDataSet
from pydeseq2.ds import DeseqStats
from pydeseq2.default_inference import DefaultInference


def main():
    rng = np.random.default_rng(7)
    n_a, n_b, n_genes = 6, 6, 60
    # Genes 0..19 are strongly upregulated in A vs B (+3.0 log2FC: mu_A=800, mu_B=100)
    # Alphabetical baseline is A, so contrast ['condition', 'A', 'B'] has vector [0, -1]
    mu_a = np.full(n_genes, 100.0)
    mu_b = np.full(n_genes, 100.0)
    mu_a[:20] = 800.0
    counts = np.zeros((n_a + n_b, n_genes), dtype=int)
    for i in range(n_a + n_b):
        mu = mu_a if i < n_a else mu_b
        p = 20.0 / (20.0 + mu)
        counts[i] = rng.negative_binomial(20.0, p)

    samples = [f"A{i}" for i in range(n_a)] + [f"B{i}" for i in range(n_b)]
    genes = [f"G{g:02d}" for g in range(n_genes)]
    counts_df = pd.DataFrame(counts, index=samples, columns=genes)
    meta_df = pd.DataFrame({"condition": ["A"] * n_a + ["B"] * n_b}, index=samples)

    inf = DefaultInference(n_cpus=1)
    dds = DeseqDataSet(counts=counts_df, metadata=meta_df, design="~condition", refit_cooks=False, inference=inf, quiet=True)
    dds.deseq2()

    # Buggy: contrast ['condition', 'A', 'B'] ([0, -1]) with alt_hypothesis='greater', lfc_null=1.0
    ds_bug = DeseqStats(dds, contrast=["condition", "A", "B"], alt_hypothesis="greater", lfc_null=1.0, inference=inf, quiet=True)
    ds_bug.summary()

    # Workaround: compute scalar thresholded Wald statistic directly from two-sided contrast log2FoldChange & lfcSE
    ds_base = DeseqStats(dds, contrast=["condition", "A", "B"], inference=inf, quiet=True)
    ds_base.summary()
    lfc = ds_base.results_df["log2FoldChange"].to_numpy(dtype=float)
    se = ds_base.results_df["lfcSE"].to_numpy(dtype=float)
    stat_fix = np.maximum(0.0, (lfc - 1.0) / se)
    pval_fix = norm.sf(stat_fix)

    bug_sig = int((ds_bug.results_df["pvalue"].iloc[:20] < 0.01).sum())
    fix_sig = int((pval_fix[:20] < 0.01).sum())
    bug_stat0 = float(ds_bug.results_df["stat"].iloc[0])
    fix_stat0 = float(stat_fix[0])

    out = {
        "schema_version": "1.0",
        "reproduced": bool(bug_sig == 0 and fix_sig >= 18 and abs(fix_stat0 - bug_stat0) > 3.0),
        "metric_name": "gene0_thresholded_wald_stat_and_true_positives",
        "expected_value": round(fix_stat0, 6),
        "actual_value": round(bug_stat0, 6),
        "max_abs_diff": round(abs(fix_stat0 - bug_stat0), 6),
        "workaround_tested": True,
        "discrepancy_resolved": bool(fix_sig >= 18),
        "workaround_value": round(fix_stat0, 6),
        "details": {
            "pydeseq2_version": importlib.metadata.version("pydeseq2"),
            "true_de_detected_p001_bug": bug_sig,
            "true_de_detected_p001_workaround": fix_sig,
            "gene0_lfc_A_vs_B": round(float(lfc[0]), 6),
            "gene0_se": round(float(se[0]), 6),
            "gene0_stat_bug": round(bug_stat0, 6),
            "gene0_stat_workaround": round(fix_stat0, 6),
        },
    }

    Path("/tmp/work").mkdir(parents=True, exist_ok=True)
    Path("/tmp/work/result.json").write_text(json.dumps(out, indent=2))
    print("\n---ERRATADB_RESULT_JSON_BEGIN---")
    print(json.dumps(out))
    print("---ERRATADB_RESULT_JSON_END---")


if __name__ == "__main__":
    main()
