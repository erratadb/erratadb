import json
from pathlib import Path
import importlib.metadata
import numpy as np
import pandas as pd
from pydeseq2.dds import DeseqDataSet
from pydeseq2.ds import DeseqStats
from pydeseq2.default_inference import DefaultInference


def main():
    rng = np.random.default_rng(11)
    n_a, n_b = 5, 5
    counts = pd.DataFrame(
        {
            "ZERO_GENE": [0] * (n_a + n_b),
            **{f"G{i}": rng.poisson(100 if i % 2 == 0 else 250, size=n_a + n_b) for i in range(1, 20)},
        },
        index=[f"A{i}" for i in range(n_a)] + [f"B{i}" for i in range(n_b)],
    )
    meta = pd.DataFrame({"condition": ["A"] * n_a + ["B"] * n_b}, index=counts.index)
    inf = DefaultInference(n_cpus=1)
    dds = DeseqDataSet(counts=counts, metadata=meta, design="~condition", refit_cooks=False, inference=inf, quiet=True)
    dds.deseq2()
    ds = DeseqStats(dds, contrast=["condition", "B", "A"], alt_hypothesis="greater", lfc_null=0.5, inference=inf, quiet=True)
    ds.summary()

    zero_stat = float(ds.results_df.loc["ZERO_GENE", "stat"])
    zero_pval = float(ds.results_df.loc["ZERO_GENE", "pvalue"])

    # Workaround: mask zero/NaN-LFC genes back to NaN
    res_fix = ds.results_df.copy()
    missing = res_fix["log2FoldChange"].isna() | (res_fix["baseMean"] <= 0)
    res_fix.loc[missing, ["stat", "pvalue", "padj"]] = np.nan
    fix_pval_is_nan = bool(pd.isna(res_fix.loc["ZERO_GENE", "pvalue"]))

    reproduced = bool(np.isfinite(zero_stat) and abs(zero_stat - 0.0) < 1e-12 and np.isfinite(zero_pval) and abs(zero_pval - 0.5) < 1e-12)
    actual_pval_str = "NaN" if not np.isfinite(zero_pval) else str(round(zero_pval, 6))
    fix_pval = float(res_fix.loc["ZERO_GENE", "pvalue"])
    wk_pval_str = "NaN" if not np.isfinite(fix_pval) else str(round(fix_pval, 6))
    out = {
        "schema_version": "1.0",
        "reproduced": reproduced,
        "metric_name": "all_zero_gene_spurious_pvalue",
        "expected_value": "NaN",
        "actual_value": actual_pval_str,
        "max_abs_diff": float(zero_pval) if (reproduced and np.isfinite(zero_pval)) else 0.0,
        "workaround_tested": True,
        "discrepancy_resolved": fix_pval_is_nan,
        "workaround_value": wk_pval_str,
        "details": {
            "pydeseq2_version": importlib.metadata.version("pydeseq2"),
            "zero_gene_stat_bug": None if not np.isfinite(zero_stat) else zero_stat,
            "zero_gene_pvalue_bug": None if not np.isfinite(zero_pval) else zero_pval,
            "zero_gene_pvalue_is_nan_after_workaround": fix_pval_is_nan,
        },
    }

    Path("/tmp/work").mkdir(parents=True, exist_ok=True)
    Path("/tmp/work/result.json").write_text(json.dumps(out, indent=2))
    print("\n---ERRATADB_RESULT_JSON_BEGIN---")
    print(json.dumps(out))
    print("---ERRATADB_RESULT_JSON_END---")


if __name__ == "__main__":
    main()
