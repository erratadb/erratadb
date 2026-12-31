import json
from pathlib import Path
import importlib.metadata
import numpy as np
import pandas as pd
from pydeseq2.dds import DeseqDataSet
from pydeseq2.ds import DeseqStats
from pydeseq2.default_inference import DefaultInference


def main():
    rng = np.random.default_rng(0)
    # Minimal 3 vs 3 KO vs WT bench design; G0 is 10x higher in KO than WT
    counts = pd.DataFrame(
        {
            "G0": [100, 110, 95, 1000, 1150, 980],
            "G1": [200, 210, 195, 205, 198, 202],
            "G2": [150, 145, 155, 152, 148, 150],
            "G3": [300, 290, 310, 295, 305, 298],
            "G4": [80, 85, 78, 82, 79, 84],
            "G5": [400, 410, 395, 405, 398, 402],
        },
        index=["WT1", "WT2", "WT3", "KO1", "KO2", "KO3"],
    )
    meta = pd.DataFrame({"condition": ["WT", "WT", "WT", "KO", "KO", "KO"]}, index=counts.index)
    inf = DefaultInference(n_cpus=1)

    # Buggy path: alphabetical baseline ('KO' < 'WT'), following error prompt to pass coeff
    dds_bug = DeseqDataSet(counts=counts, metadata=meta, design="~condition", refit_cooks=False, inference=inf, quiet=True)
    dds_bug.deseq2()
    ds_bug = DeseqStats(dds_bug, contrast=["condition", "KO", "WT"], inference=inf, quiet=True)
    ds_bug.summary()
    unshrunk_lfc = float(ds_bug.results_df.loc["G0", "log2FoldChange"])
    wald_stat = float(ds_bug.results_df.loc["G0", "stat"])
    ds_bug.lfc_shrink(coeff="condition[T.WT]")
    bug_lfc = float(ds_bug.results_df.loc["G0", "log2FoldChange"])
    bug_stat_after = float(ds_bug.results_df.loc["G0", "stat"])

    # Workaround: explicitly set WT as reference level in formula
    dds_fix = DeseqDataSet(
        counts=counts,
        metadata=meta,
        design='~ C(condition, Treatment(reference="WT"))',
        refit_cooks=False,
        inference=inf,
        quiet=True,
    )
    dds_fix.deseq2()
    ds_fix = DeseqStats(dds_fix, contrast=["condition", "KO", "WT"], inference=inf, quiet=True)
    ds_fix.summary()
    ds_fix.lfc_shrink()
    fix_lfc = float(ds_fix.results_df.loc["G0", "log2FoldChange"])

    out = {
        "schema_version": "1.0",
        "reproduced": bool(unshrunk_lfc > 2.5 and wald_stat > 5.0 and bug_lfc < -2.0 and bug_stat_after > 5.0),
        "metric_name": "G0_ko_vs_wt_shrunk_lfc_sign_flip",
        "expected_value": round(fix_lfc, 6),
        "actual_value": round(bug_lfc, 6),
        "max_abs_diff": round(abs(fix_lfc - bug_lfc), 6),
        "workaround_tested": True,
        "discrepancy_resolved": bool(fix_lfc > 2.5 and np.sign(fix_lfc) == np.sign(wald_stat)),
        "workaround_value": round(fix_lfc, 6),
        "details": {
            "pydeseq2_version": importlib.metadata.version("pydeseq2"),
            "G0_unshrunk_lfc": round(unshrunk_lfc, 6),
            "G0_wald_stat_unchanged": round(bug_stat_after, 6),
            "G0_bug_shrunk_lfc": round(bug_lfc, 6),
            "G0_workaround_shrunk_lfc": round(fix_lfc, 6),
        },
    }

    Path("/tmp/work").mkdir(parents=True, exist_ok=True)
    Path("/tmp/work/result.json").write_text(json.dumps(out, indent=2))
    print("\n---ERRATADB_RESULT_JSON_BEGIN---")
    print(json.dumps(out))
    print("---ERRATADB_RESULT_JSON_END---")


if __name__ == "__main__":
    main()
