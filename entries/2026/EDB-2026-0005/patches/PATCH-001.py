"""ErrataDB Runtime Hotfix for EDB-2026-0005 (PyDESeq2 wald_test NaN clamping).

Masks all-zero and non-finite-LFC genes back to NaN and recomputes
Benjamini-Hochberg adjusted p-values in pure NumPy after running
DeseqStats.summary() with alt_hypothesis in {"greater", "less", "lessAbs"}.

Usage:
    # Option 1: save this file as pydeseq2_nan_hotfix.py on your PYTHONPATH:
    from pydeseq2_nan_hotfix import fix_onesided_nan_results
    clean_df = fix_onesided_nan_results(ds.results_df)

    # Option 2: load directly from PATCH-001.py (or downloaded EDB-2026-0005-PATCH-001.py):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pydeseq2_nan_hotfix", "PATCH-001.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    clean_df = mod.fix_onesided_nan_results(ds.results_df)
"""

import numpy as np


def _bh_adjust(pvals):
    """Exact Benjamini-Hochberg step-up FDR adjustment in pure NumPy."""
    p = np.asarray(pvals, dtype=float)
    m = p.size
    if m == 0:
        return np.empty(0, dtype=float)
    order = np.argsort(p, kind="mergesort")
    ranked = p[order]
    ranks = np.arange(1, m + 1, dtype=float)
    adj_sorted = np.minimum.accumulate((ranked * (m / ranks))[::-1])[::-1]
    adj_sorted = np.clip(adj_sorted, 0.0, 1.0)
    adj = np.empty(m, dtype=float)
    adj[order] = adj_sorted
    return adj


def fix_onesided_nan_results(results_df):
    """Restore NaN stat/pvalue/padj for zero-count or non-finite LFC genes."""
    res = results_df.copy()
    lfc = np.asarray(res["log2FoldChange"], dtype=float)
    base_mean = np.asarray(res["baseMean"], dtype=float)
    missing = (~np.isfinite(lfc)) | (~np.isfinite(base_mean)) | (base_mean <= 0)
    for col in ("stat", "pvalue", "padj"):
        if col in res.columns:
            res.loc[missing, col] = np.nan
    if "padj" not in res.columns:
        res["padj"] = np.nan
    valid = np.isfinite(np.asarray(res["pvalue"], dtype=float))
    res.loc[~valid, "padj"] = np.nan
    if np.any(valid):
        res.loc[valid, "padj"] = _bh_adjust(res.loc[valid, "pvalue"].to_numpy(dtype=float))
    return res
