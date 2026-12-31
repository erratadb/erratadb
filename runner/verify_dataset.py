#!/usr/bin/env python3
"""Deterministic, offline (--network=none) verifier for ErrataDB Dataset Errata (EDE).

Security & trust model:
- No entry supplies executable code. Only trusted, reviewed profile functions in
  this module execute against a bounded (`<= 65,536` byte) ASCII JSON `slice.json`.
- Supports direct execution inside a hardened `--network=none` Docker container
  (`--docker` host wrapper) as well as direct offline invocation for unit tests.
- Verifies:
  1. `entry.yaml` schema + Australian-law editorial copy lint.
  2. `slice.json` byte size (`<= 65,536` bytes), no duplicate JSON keys, exact SHA-256
     binding to `entry.yaml:slice_sha256`.
  3. Profile-specific mathematical/mechanical invariants:
     - `gepia2-laml-comparator-v1`: GEPIA2 tissue table + normal barplots vs Xena TOIL K-562 medians.
     - `gepia2-laml-comparator-v2`: Adds UCSCXenaShiny IDs and GEPIA3 normal distributions.
     - `gtex-marrow-recount-v1`: GTEx freeze flags, recount run joins and catalogue labels.
     - `sex-label-mismatch-v1`: Library-size-normalized log2(CPM+1) XIST vs Y-core bimodal two-axis
       classifier against deposited sex metadata (excluding dual-positive XIST+Y+ AMBIG tumors).
     - `channel-label-inversion-v1`: Exact Mann-Whitney / ROC-AUC polarity check from per-slide
       channel intensity histogram/quantile bins against deposited compartment labels.
     - `excel-date-mangling-v1`: Objective detection of Excel date-formatted strings or Excel serial
       date integers in a deposited gene-symbol column, plus resulting collapsed duplicate row IDs.
     - `duplicate-sample-columns-v1`: Exact SHA-256 / L1 vector equality across distinct deposited
       sample columns (e.g., ARCHS4 duplicate GSMs or FASTQ+BAM double ingestion).
     - `double-log-normalization-v1`: Exact constant-sum second-pass expm1(X) check, single-pass
       inversion falsification, and safeguarded Newton-Raphson recovery of integer counts matching
       deposited nCount_RNA (and optional raw/X counts) to machine precision.
     - `paired-tumour-normal-inversion-v1`: Symmetric tumour/normal marker inversion across paired
       -01/-11 patient aliquots in one or more expression matrices, plus fold-change and DNA context checks.
     - `cross-mirror-aliquot-divergence-v1`: Cross-mirror barcode discordance (self-r < 0.70 vs
       cohort median >= 0.90), neighbour cross-correlation, sex/lineage marker flips, and dual legacy UUIDs.
     - `unredacted-duplicate-patient-v1`: Unredacted multi-ID same-patient pairs cited in upstream
       GDC annotations with intra-cohort correlation verification for stacked biopsies.
     - `batch-cross-contamination-v1`: Exact Fisher exact batch enrichment (OR >= 10, p < 1e-4) for
       opposite-sex outliers and 2x2 foreign-organ co-processing elevation in multi-tissue RNA-seq.
     - `matrix-na-neg-and-redaction-leak-v1`: Matrix NA/negative cell counts, percentage/min bounds,
       MD5 metadata check, and officially redacted barcode overlap with orthogonal lineage markers.
     - `mirror-cohort-truncation-v1`: Exact 4-way Venn subset counts and platform-driven cohort
       truncation (>= 25% drop dominated by Illumina GA) across repository mirrors.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from agents.dataset_copy_lint import lint_dataset_entry_copy
except ImportError:
    lint_dataset_entry_copy = None  # type: ignore[assignment]

MAX_SLICE_BYTES = 65536
MAX_ENTRY_BYTES = 131072
MAX_API_ENTRY_BYTES = 2 * 1024 * 1024
DEFAULT_DOCKER_IMAGE = "erratadb-sandbox-py:local"

_DATASET_ENTRY_CORE_KEYS = frozenset({
    "schema_version",
    "id",
    "domain",
    "title",
    "discovered_at",
    "submitted_at",
    "submitted_by",
    "credit",
    "target",
    "defect_class",
    "profile",
    "severity",
    "summary",
    "finding",
    "limitation",
    "recommended_action",
    "headline_metric",
    "sources",
    "slice_sha256",
    "upstream_status",
    "linked_papers",
    "references",
})
_API_WRAPPER_HINT_KEYS = frozenset({
    "verification_report",
    "paper_checks",
    "paper_checks_counts",
    "verifier_url",
    "verifier_full_url",
    "verifier_sha256",
    "verifier_verification_note",
    "api_version",
    "generated_at",
    "kind",
    "url",
    "json_url",
    "markdown_url",
    "slice_url",
    "badge_url",
    "sources_count",
    "linked_papers_count",
    "slice_bytes",
    "verification",
})


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _load_strict_json(raw: bytes) -> Any:
    def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k!r}")
            out[k] = v
        return out

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"Non-standard JSON constant disallowed: {token!r}")

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_pairs,
        parse_constant=_reject_constant,
    )


def _assert_no_symlink_components(path: Path, *, stop_at: Path | None = None) -> None:
    cur = path
    while True:
        if cur.is_symlink():
            raise ValueError(f"Symlink component disallowed: {cur}")
        if stop_at is not None and cur == stop_at:
            break
        if cur.parent == cur:
            break
        cur = cur.parent


def _read_bounded_file(path: Path, max_bytes: int = MAX_SLICE_BYTES) -> bytes:
    _require(not path.is_symlink() and path.is_file(), f"Required regular file missing or symlink: {path}")
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    _require(len(raw) <= max_bytes, f"File exceeds {max_bytes} byte limit (>{max_bytes} bytes): {path.name}")
    return raw


# ---------------------------------------------------------------------------
# Profile 1: gepia2-laml-comparator-v1
# ---------------------------------------------------------------------------
_GEPIA2_GENES = {
    "HBE1": "ENSG00000213931.5",
    "HBG2": "ENSG00000196565.12",
    "RPS4Y1": "ENSG00000129824.15",
}
_GEPIA2_ROW = ["LAML", "Acute Myeloid Leukemia", "173", "-", "Bone Marrow", "70"]


def _gepia2_normal_bar(gene: str, html_text: str) -> float:
    _require(re.findall(r"var gene='([^']+)'", html_text) == [gene], f"{gene}: gene mismatch in barplot HTML")
    _require(
        'var yaxis = "Expression - TPM"' in html_text
        and bool(re.search(r"y: n,\s*marker: \{[^}]*\},\s*name: 'Normal'", html_text)),
        f"{gene}: unexpected GEPIA2 barplot semantics",
    )

    def _series(key: str) -> list[Any]:
        matches = re.findall(r"var " + key + r"=(\[.*?\])", html_text)
        _require(len(matches) == 1, f"{gene}: missing or duplicate JS series {key}")
        return _load_strict_json(matches[0].encode("utf-8"))

    types, values = _series("types"), _series("n")
    _require(len(types) == len(values) and types.count("LAML") == 1, f"{gene}: LAML index missing/ambiguous")
    val = values[types.index("LAML")]
    _require(type(val) in (int, float) and math.isfinite(val) and val >= 0, f"{gene}: invalid bar value")
    return float(val)


def _verify_gepia2_laml_comparator_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(set(s.keys()) == {"portal_row", "bars", "gtex", "combined", "log2", "genes", "unit"}, "unexpected slice keys")
    _require(s["portal_row"] == _GEPIA2_ROW, "GEPIA2 LAML portal row mismatch")
    _require(s["genes"] == _GEPIA2_GENES and s["unit"] == "log2(tpm+0.001)", "gene map or unit mismatch")

    gt = s["gtex"]
    combined = s["combined"]
    _require(len(gt) == 102 and len(combined) == 70 and set(combined.keys()) <= set(gt.keys()), "GTEx/Xena ID join failed")

    for sid, fields in gt.items():
        _require(
            bool(re.fullmatch(r"K-562-SM-[A-Z0-9]{5}", sid))
            and fields == ["GTEX", "Bone Marrow", "Cells - Leukemia cell line (CML)", "K-562", "female"],
            f"unexpected GTEx phenotype record for {sid}",
        )
    for sid, fields in combined.items():
        _require(fields == ["GTEX", "Bone Marrow", "Cell Line"], f"unexpected combined phenotype record for {sid}")

    sources_by_name = {src["name"]: src for src in entry.get("sources") or []}
    _require(set(s["bars"].keys()) == set(_GEPIA2_GENES.keys()) == set(s["log2"].keys()), "marker set mismatch")

    markers: dict[str, dict[str, float]] = {}
    table_rows: list[list[Any]] = [
        ["TCGA-LAML GTEx control row", "Bone Marrow (N=70, GTEx Normal)", "70 K-562 CML cell-line IDs (1 cell line)", "100% K-562 in Xena"],
    ]
    for gene in sorted(_GEPIA2_GENES.keys()):
        html_text = s["bars"][gene]
        bar_src = sources_by_name.get(f"{gene}.html")
        _require(bar_src is not None, f"missing source entry for {gene}.html")
        _require(_sha256_bytes(html_text.encode("utf-8")) == bar_src["sha256"], f"{gene}.html SHA-256 mismatch")
        bar_val = _gepia2_normal_bar(gene, html_text)
        vals = s["log2"][gene]
        _require(set(vals.keys()) == set(combined.keys()), f"{gene}: matrix columns mismatch")
        _require(all(type(x) in (int, float) and math.isfinite(x) for x in vals.values()), f"{gene}: non-finite values")
        tpm_med = round(median(max(0.0, 2.0 ** float(x) - 0.001) for x in vals.values()), 2)
        _require(tpm_med == round(bar_val, 2), f"{gene}: Xena median {tpm_med} != GEPIA2 bar {bar_val}")
        markers[gene] = {"gepia2_normal_tpm": round(bar_val, 2), "xena_k562_median_tpm": tpm_med}
        table_rows.append([f"{gene} Normal TPM", f"{bar_val:,.2f} TPM (GEPIA2)", f"{tpm_med:,.2f} TPM (Xena K-562)", "Exact 2-dp match"])

    metrics = {
        "portal_row": _GEPIA2_ROW,
        "gtex_standalone_bone_marrow_ids": len(gt),
        "xena_combined_bone_marrow_ids": len(combined),
        "k562_ids": len(combined),
        "distinct_cell_lines": len({gt[k][3] for k in combined}),
        "markers": markers,
    }
    evidence_table = {
        "caption": "GEPIA2 LAML Normal comparator row and marker medians compared against UCSC Xena TOIL GTEx Bone Marrow records.",
        "headers": ["Metric", "GEPIA2 Display", "UCSC Xena TOIL (N=70)", "Status"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 2: sex-label-mismatch-v1
# ---------------------------------------------------------------------------
_DEFAULT_Y_MARKERS = {"RPS4Y1", "DDX3Y", "KDM5D", "UTY", "EIF1AY", "ZFY", "USP9Y"}


def _verify_sex_label_mismatch_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "sex-label-mismatch-v1", "slice.profile mismatch")
    unit = s.get("unit")
    _require(unit in ("raw_counts", "log2_cpm"), f"unsupported unit: {unit!r}")

    y_markers = list(s.get("y_markers") or [])
    _require(
        len(y_markers) >= 3
        and len(set(y_markers)) == len(y_markers)
        and all(isinstance(g, str) and g in _DEFAULT_Y_MARKERS for g in y_markers),
        "y_markers must contain >= 3 distinct approved Y-chromosome markers",
    )
    samples = list(s.get("samples") or [])
    _require(len(samples) >= 4, "sex-label-mismatch-v1 requires >= 4 samples")

    # Thresholds for two-axis separation (explicitly configurable within safe bounds, defaults enforce clear gap)
    th = s.get("thresholds") or {}
    xist_high = float(th.get("xist_high_lcpm", 5.2))
    y_low = float(th.get("y_low_lcpm", 1.8))
    xist_low = float(th.get("xist_low_lcpm", 5.0))
    y_high = float(th.get("y_high_lcpm", 3.2))
    min_margin = float(th.get("min_axis_margin", 2.0))
    _require(
        all(math.isfinite(v) for v in (xist_high, y_low, xist_low, y_high, min_margin))
        and xist_high > xist_low
        and y_high > y_low
        and min_margin >= 1.5,
        "invalid two-axis thresholds (require finite values, xist_high > xist_low, y_high > y_low, min_margin >= 1.5)",
    )

    seen_ids: set[str] = set()
    concordant = 0
    discordant_f_to_xy = 0
    discordant_m_to_xx = 0
    ambiguous = 0
    by_group: dict[str, dict[str, int]] = {}
    discordant_examples: list[list[Any]] = []
    concordant_examples: list[list[Any]] = []

    xx_diffs: list[float] = []
    xy_diffs: list[float] = []

    for rec in samples:
        _require(isinstance(rec, dict), "sample record must be object")
        sid = str(rec.get("sample_id") or "").strip()
        _require(bool(sid) and sid not in seen_ids, f"missing or duplicate sample_id: {sid!r}")
        seen_ids.add(sid)

        deposited = str(rec.get("deposited_sex") or "").strip().upper()
        _require(deposited in ("F", "M"), f"deposited_sex must be F or M for {sid}")
        group = str(rec.get("group") or "Cohort").strip() or "Cohort"

        if unit == "raw_counts":
            lib = float(rec.get("library_size", 0.0))
            _require(math.isfinite(lib) and lib > 0.0, f"library_size must be > 0 for {sid}")
            x_raw = float(rec["xist"])
            _require(math.isfinite(x_raw) and x_raw >= 0.0, f"invalid xist for {sid}")
            x_lcpm = math.log2((x_raw / lib) * 1e6 + 1.0)
            y_dict = rec.get("y_counts") or {}
            _require(set(y_markers) <= set(y_dict.keys()), f"missing y_counts markers for {sid}")
            y_lcpms = []
            for g in y_markers:
                yv = float(y_dict[g])
                _require(math.isfinite(yv) and yv >= 0.0, f"invalid Y count {g} for {sid}")
                y_lcpms.append(math.log2((yv / lib) * 1e6 + 1.0))
        else:
            x_lcpm = float(rec["xist_lcpm"])
            _require(math.isfinite(x_lcpm) and x_lcpm >= 0.0, f"invalid xist_lcpm for {sid}")
            y_dict = rec.get("y_lcpm") or {}
            _require(set(y_markers) <= set(y_dict.keys()), f"missing y_lcpm markers for {sid}")
            y_lcpms = [float(y_dict[g]) for g in y_markers]
            _require(all(math.isfinite(v) and v >= 0.0 for v in y_lcpms), f"non-finite y_lcpm for {sid}")

        y_med = float(median(y_lcpms))
        diff = x_lcpm - y_med

        # Dual-positive XIST+Y+ samples are explicitly classified AMBIG first (never flagged as swaps)
        if x_lcpm >= xist_high and y_med >= y_high:
            inferred = "AMBIG"
        elif x_lcpm >= xist_high and y_med <= y_low and diff >= min_margin:
            inferred = "F"
            xx_diffs.append(diff)
        elif x_lcpm <= xist_low and y_med >= y_high and diff <= (xist_low - y_high + 1.5):
            inferred = "M"
            xy_diffs.append(diff)
        else:
            inferred = "AMBIG"

        gstat = by_group.setdefault(group, {"total": 0, "concordant": 0, "discordant": 0, "ambiguous": 0})
        gstat["total"] += 1
        if inferred == "AMBIG":
            ambiguous += 1
            gstat["ambiguous"] += 1
        elif inferred == deposited:
            concordant += 1
            gstat["concordant"] += 1
            if len(concordant_examples) < 4:
                concordant_examples.append([
                    sid,
                    group,
                    deposited,
                    "Concordant XY" if inferred == "M" else "Concordant XX",
                    f"{x_lcpm:.2f}",
                    f"{y_med:.2f}",
                ])
        else:
            gstat["discordant"] += 1
            if deposited == "F" and inferred == "M":
                discordant_f_to_xy += 1
            else:
                discordant_m_to_xx += 1
            if len(discordant_examples) < 12:
                discordant_examples.append([
                    sid,
                    group,
                    deposited,
                    "Discordant XY (Y+ / low XIST)" if inferred == "M" else "Discordant XX (high XIST / low Y)",
                    f"{x_lcpm:.2f}",
                    f"{y_med:.2f}",
                ])

    total_discordant = discordant_f_to_xy + discordant_m_to_xx
    evaluable = concordant + total_discordant
    _require(total_discordant >= 1, "no discordant sex labels reproduced in slice")
    _require(evaluable >= 1, "no evaluable samples in slice")

    min_gap = None
    if xx_diffs and xy_diffs:
        min_gap = round(min(xx_diffs) - max(xy_diffs), 3)
        _require(min_gap >= min_margin, f"XX/XY bimodal separation gap {min_gap} below {min_margin}")

    group_summaries: list[str] = []
    for grp in sorted(by_group.keys()):
        st = by_group[grp]
        grp_eval = st["concordant"] + st["discordant"]
        if grp_eval > 0:
            rate_str = f"{st['discordant']} disc."
        else:
            rate_str = "N/A"
        group_summaries.append(f"{grp}: {st['concordant']}/{st['total']} ({rate_str})")

    caption = "Cohorts: " + "; ".join(group_summaries) + " (log2(CPM+1))."
    if len(caption) > 420:
        caption = (
            f"Summary across {len(by_group)} cohorts: {concordant}/{len(samples)} concordant, "
            f"{total_discordant} discordant, {ambiguous} ambiguous (log2(CPM+1))."
        )

    table_rows: list[list[Any]] = concordant_examples[:3] + discordant_examples[:10]

    metrics = {
        "total_samples": len(samples),
        "evaluable_samples": evaluable,
        "concordant_samples": concordant,
        "discordant_samples": total_discordant,
        "discordant_f_to_xy": discordant_f_to_xy,
        "discordant_m_to_xx": discordant_m_to_xx,
        "ambiguous_samples": ambiguous,
        "discordance_rate": round(total_discordant / evaluable, 4),
        "xx_xy_axis_gap_lcpm": min_gap,
        "by_group": by_group,
    }
    evidence_table = {
        "caption": caption,
        "headers": ["Sample ID", "Cohort", "Deposited SEX", "Marker Profile", "XIST log2CPM", "Y-core med."],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 3: channel-label-inversion-v1
# ---------------------------------------------------------------------------
def _roc_auc_from_binned_counts(pos_counts: list[int], neg_counts: list[int]) -> float:
    _require(len(pos_counts) == len(neg_counts) and len(pos_counts) >= 8, "histogram bins must match and have >= 8 bins")
    for p, n in zip(pos_counts, neg_counts):
        _require(type(p) is int and type(n) is int and p >= 0 and n >= 0, "bin counts must be non-negative integers")
    n_pos = sum(pos_counts)
    n_neg = sum(neg_counts)
    _require(n_pos > 0 and n_neg > 0, "positive and negative bin totals must be > 0")
    cum_neg = 0
    u_stat = 0.0
    for p, n in zip(pos_counts, neg_counts):
        u_stat += p * (cum_neg + 0.5 * n)
        cum_neg += n
    return u_stat / (n_pos * n_neg)


def _histogram_median_bounds(counts: list[int], bin_edges: list[float]) -> tuple[float, float]:
    total = sum(counts)
    low_rank = (total + 1) // 2
    high_rank = (total + 2) // 2
    cum = 0
    lo_edge = float(bin_edges[0])
    hi_edge = float(bin_edges[-1])
    found_lo = False
    for idx, c in enumerate(counts):
        cum += c
        if not found_lo and cum >= low_rank:
            lo_edge = float(bin_edges[idx])
            found_lo = True
        if cum >= high_rank:
            hi_edge = float(bin_edges[idx + 1])
            break
    return lo_edge, hi_edge


def _verify_channel_label_inversion_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "channel-label-inversion-v1", "slice.profile mismatch")
    channel = str(s.get("channel_column") or "").strip()
    label_col = str(s.get("label_column") or "").strip()
    pos_label = str(s.get("positive_label") or "").strip()
    _require(bool(channel and label_col and pos_label), "missing channel_column/label_column/positive_label")

    bin_edges = list(s.get("bin_edges") or [])
    _require(len(bin_edges) >= 9 and all(type(x) in (int, float) and math.isfinite(x) for x in bin_edges), "invalid bin_edges")
    _require(all(bin_edges[i] < bin_edges[i + 1] for i in range(len(bin_edges) - 1)), "bin_edges must be strictly increasing")
    expected_bins = len(bin_edges) - 1

    slides = list(s.get("slides") or [])
    _require(len(slides) >= 2, "requires >= 2 slides/batches to establish polarity inversion")

    ref_min_auc = float(s.get("reference_min_auc", 0.70))
    inv_max_auc = float(s.get("inverted_max_auc", 0.45))
    _require(0.55 <= ref_min_auc <= 0.99 and 0.01 <= inv_max_auc <= 0.49, "invalid AUC polarity thresholds")

    seen_slides: set[str] = set()
    ref_slides: list[dict[str, Any]] = []
    inv_slides: list[dict[str, Any]] = []
    other_slides: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []

    for sl in slides:
        _require(isinstance(sl, dict), "slide entry must be object")
        sid = str(sl.get("slide_id") or "").strip()
        _require(bool(sid) and sid not in seen_slides, f"missing or duplicate slide_id: {sid!r}")
        seen_slides.add(sid)
        batch = str(sl.get("batch") or "unknown").strip()
        pos_bins = list(sl.get("pos_bin_counts") or [])
        neg_bins = list(sl.get("neg_bin_counts") or [])
        _require(len(pos_bins) == expected_bins and len(neg_bins) == expected_bins, f"{sid}: bin count mismatch")

        auc = _roc_auc_from_binned_counts(pos_bins, neg_bins)
        n_pos = sum(pos_bins)
        n_neg = sum(neg_bins)
        pos_med = float(sl["pos_median"])
        neg_med = float(sl["neg_median"])
        _require(math.isfinite(pos_med) and math.isfinite(neg_med), f"{sid}: non-finite medians")
        pos_lo, pos_hi = _histogram_median_bounds(pos_bins, bin_edges)
        neg_lo, neg_hi = _histogram_median_bounds(neg_bins, bin_edges)
        _require(
            pos_lo <= pos_med <= pos_hi,
            f"{sid}: pos_median {pos_med} outside histogram median interval [{pos_lo}, {pos_hi}]",
        )
        _require(
            neg_lo <= neg_med <= neg_hi,
            f"{sid}: neg_median {neg_med} outside histogram median interval [{neg_lo}, {neg_hi}]",
        )

        if auc >= ref_min_auc:
            polarity = "expected_positive"
            polarity_label = "Reference positive"
            ref_slides.append({"slide_id": sid, "batch": batch, "auc": round(auc, 4), "n_pos": n_pos, "n_neg": n_neg})
        elif auc <= inv_max_auc and pos_med < neg_med:
            polarity = "inverted"
            polarity_label = "Inverted"
            inv_slides.append({"slide_id": sid, "batch": batch, "auc": round(auc, 4), "n_pos": n_pos, "n_neg": n_neg})
        else:
            polarity = "intermediate"
            polarity_label = "Intermediate"
            other_slides.append({"slide_id": sid, "batch": batch, "auc": round(auc, 4), "n_pos": n_pos, "n_neg": n_neg})

        table_rows.append([
            sid,
            batch,
            f"{n_pos:,} / {n_neg:,}",
            f"{pos_med:.1f} vs {neg_med:.1f}",
            f"{auc:.4f}",
            polarity_label,
        ])

    _require(len(ref_slides) >= 1 and len(inv_slides) >= 1, "must reproduce both >=1 reference-positive and >=1 inverted slide")

    metrics = {
        "channel_column": channel,
        "label_column": label_col,
        "positive_label": pos_label,
        "histogram_bins": expected_bins,
        "total_slides": len(slides),
        "reference_positive_slides": len(ref_slides),
        "inverted_slides": len(inv_slides),
        "intermediate_slides": len(other_slides),
        "reference_auc_range": [min(x["auc"] for x in ref_slides), max(x["auc"] for x in ref_slides)],
        "inverted_auc_range": [min(x["auc"] for x in inv_slides), max(x["auc"] for x in inv_slides)],
        "inverted_slide_ids": [x["slide_id"] for x in inv_slides],
        "inverted_total_cells": sum(x["n_pos"] + x["n_neg"] for x in inv_slides),
    }
    evidence_table = {
        "caption": f"Per-slide binned Mann-Whitney ROC-AUC ({expected_bins} histogram bins) and exact median {channel} intensity ({label_col}=='{pos_label}' vs other cells).",
        "headers": ["Slide", "Batch", "Pos / Other Cells", "Median (Pos vs Other)", "Binned ROC-AUC", "Polarity"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 4: excel-date-mangling-v1
# ---------------------------------------------------------------------------
_MONTH_MAX_DAYS = {
    "jan": 31, "feb": 29, "mar": 31, "apr": 30, "may": 31, "jun": 30,
    "jul": 31, "aug": 31, "sep": 30, "oct": 31, "nov": 30, "dec": 31,
}
_EXCEL_DAY_MONTH_RE = re.compile(
    r"^(?:(?P<d1>\d{1,2})-(?P<m1>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)|(?P<m2>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(?P<d2>\d{1,2}))$",
    re.IGNORECASE,
)
_EXCEL_ISO_RE = re.compile(r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})$")
_EXCEL_SLASH_RE = re.compile(r"^(?P<a>\d{1,2})/(?P<b>\d{1,2})/(?P<y>\d{2,4})$")
_EXCEL_SERIAL_RE = re.compile(r"^4[0-6]\d{3}$")


def _classify_excel_date_token(sym: str, *, allow_serial: bool = False) -> str | None:
    s = sym.strip()
    m_dm = _EXCEL_DAY_MONTH_RE.match(s)
    if m_dm:
        mon = (m_dm.group("m1") or m_dm.group("m2")).lower()
        day = int(m_dm.group("d1") or m_dm.group("d2"))
        if 1 <= day <= _MONTH_MAX_DAYS[mon]:
            return "day_month"
        return None
    m_iso = _EXCEL_ISO_RE.match(s)
    if m_iso:
        y, mo, d = int(m_iso.group("y")), int(m_iso.group("m")), int(m_iso.group("d"))
        if 1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= calendar.monthrange(y, mo)[1]:
            return "iso_date"
        return None
    m_sl = _EXCEL_SLASH_RE.match(s)
    if m_sl:
        a, b, y = int(m_sl.group("a")), int(m_sl.group("b")), int(m_sl.group("y"))
        if y < 100:
            y += 2000
        if 1900 <= y <= 2100:
            if (1 <= a <= 12 and 1 <= b <= calendar.monthrange(y, a)[1]) or (
                1 <= b <= 12 and 1 <= a <= calendar.monthrange(y, b)[1]
            ):
                return "slash_date"
        return None
    if allow_serial and _EXCEL_SERIAL_RE.match(s):
        return "serial_int"
    return None


def _verify_excel_date_mangling_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "excel-date-mangling-v1", "slice.profile mismatch")
    sym_col = str(s.get("symbol_column") or "").strip()
    total_rows = int(s.get("total_data_rows", 0))
    total_cols = int(s.get("total_columns", 0))
    _require(bool(sym_col) and total_rows > 0 and total_cols >= 2, "invalid table summary fields")

    mangled_rows = list(s.get("mangled_rows") or [])
    _require(len(mangled_rows) >= 1, "mangled_rows cannot be empty")

    seen_row_nums: set[int] = set()
    by_pattern: dict[str, int] = {}
    token_counts: dict[str, int] = {}
    table_rows: list[list[Any]] = []

    for rec in mangled_rows:
        _require(isinstance(rec, dict), "mangled_rows item must be object")
        rnum = int(rec["row_number"])
        _require(2 <= rnum <= total_rows + 1 and rnum not in seen_row_nums, f"invalid/duplicate row_number {rnum}")
        seen_row_nums.add(rnum)
        sym = str(rec["raw_symbol"]).strip()
        allow_serial = bool(rec.get("spreadsheet_serial_evidence") is True)
        pat = _classify_excel_date_token(sym, allow_serial=allow_serial)
        _require(pat is not None, f"row {rnum} symbol {sym!r} is not a valid calendar Excel date token")
        by_pattern[pat] = by_pattern.get(pat, 0) + 1
        token_counts[sym] = token_counts.get(sym, 0) + 1

        preview_vals = rec.get("first_values") or []
        _require(isinstance(preview_vals, list) and len(preview_vals) >= 1, f"row {rnum} missing numeric preview")
        _require(all(type(v) in (int, float) and math.isfinite(v) for v in preview_vals), f"row {rnum} non-finite values")
        likely_gene = str(rec.get("likely_original_family") or "MARCH/SEPT/DEC/MEMO family")
        if len(table_rows) < 40:
            table_rows.append([
                rnum,
                sym,
                pat,
                likely_gene,
                ", ".join(str(v) for v in preview_vals[:3]),
            ])

    dup_tokens = {tok: cnt for tok, cnt in sorted(token_counts.items()) if cnt > 1}
    metrics = {
        "symbol_column": sym_col,
        "total_data_rows": total_rows,
        "total_columns": total_cols,
        "mangled_row_count": len(mangled_rows),
        "pattern_counts": by_pattern,
        "duplicate_collapsed_tokens": dup_tokens,
        "duplicate_collapsed_token_count": len(dup_tokens),
    }
    evidence_table = {
        "caption": f"Verified Excel date-mangled gene symbols extracted directly from column '{sym_col}' ({len(mangled_rows)} affected rows).",
        "headers": ["File Row", "Deposited Symbol", "Pattern", "Affected Gene Family", "First Count Values"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 5: duplicate-sample-columns-v1
# ---------------------------------------------------------------------------
def _verify_duplicate_sample_columns_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "duplicate-sample-columns-v1", "slice.profile mismatch")
    total_samples = int(s.get("total_samples", 0))
    total_features = int(s.get("total_features", 0))
    _require(total_samples >= 2 and total_features >= 10, "invalid matrix dimensions")

    groups = list(s.get("duplicate_groups") or [])
    _require(len(groups) >= 1, "duplicate_groups cannot be empty")

    seen_cols: set[str] = set()
    dup_col_count = 0
    probe_lengths: list[int] = []
    table_rows: list[list[Any]] = []
    for grp in groups:
        _require(isinstance(grp, dict), "duplicate_groups item must be object")
        cols = list(grp.get("sample_ids") or [])
        _require(len(cols) >= 2 and len(set(cols)) == len(cols), "each group needs >= 2 distinct sample_ids")
        for c in cols:
            _require(isinstance(c, str) and bool(c.strip()) and c not in seen_cols, f"invalid or repeated sample_id {c!r}")
            seen_cols.add(c)
        col_digests = grp.get("column_sha256_by_sample")
        if isinstance(col_digests, dict):
            _require(set(col_digests.keys()) == set(cols), "column_sha256_by_sample must cover all sample_ids")
            digest_vals = [str(col_digests[c] or "") for c in cols]
            _require(all(bool(re.fullmatch(r"[0-9a-f]{64}", d)) for d in digest_vals), "invalid per-column SHA-256")
            _require(len(set(digest_vals)) == 1, "per-column SHA-256 digests do not match inside duplicate group")
            vec_sha = digest_vals[0]
        else:
            vec_sha = str(grp.get("column_vector_sha256") or "")
            _require(bool(re.fullmatch(r"[0-9a-f]{64}", vec_sha)), "invalid column_vector_sha256")
        probe_vals = grp.get("probe_values") or {}
        _require(isinstance(probe_vals, dict) and set(probe_vals.keys()) == set(cols), "probe_values must cover all sample_ids")
        first_vec = probe_vals[cols[0]]
        _require(
            isinstance(first_vec, list)
            and 5 <= len(first_vec) <= total_features
            and all(type(v) in (int, float) and math.isfinite(v) for v in first_vec),
            "probe vector needs >= 5 finite numeric features (<= total_features)",
        )
        for c in cols[1:]:
            vec = probe_vals[c]
            _require(
                isinstance(vec, list)
                and len(vec) == len(first_vec)
                and all(type(v) in (int, float) and math.isfinite(v) for v in vec)
                and vec == first_vec,
                f"probe vector mismatch inside duplicate group for {c}",
            )
        dup_col_count += len(cols)
        probe_lengths.append(len(first_vec))
        if len(table_rows) < 20:
            table_rows.append([
                " == ".join(cols),
                len(cols),
                vec_sha[:16] + "...",
                f"{len(first_vec)} probes identical (L1 = 0)",
            ])

    _require(dup_col_count <= total_samples, f"affected columns ({dup_col_count}) exceed total_samples ({total_samples})")

    metrics = {
        "total_samples": total_samples,
        "total_features": total_features,
        "duplicate_group_count": len(groups),
        "affected_sample_columns": dup_col_count,
        "redundant_extra_columns": dup_col_count - len(groups),
        "verified_probe_feature_count": min(probe_lengths),
    }
    evidence_table = {
        "caption": f"Pinned per-column SHA-256 digests and identical probe vectors across {min(probe_lengths)} sampled features (declared matrix: {total_features:,} features x {total_samples:,} samples).",
        "headers": ["Identical Sample Columns", "Multiplicity", "Pinned Column SHA-256", "Slice Probe Check"],
        "rows": table_rows,
    }
    return metrics, evidence_table


def _check_capture_manifest(entry: dict[str, Any], s: dict[str, Any], names: set[str]) -> None:
    sources = entry["sources"]
    _require(len(sources) == len(names) and {r["name"] for r in sources} == names,
             "missing, duplicate or unexpected capture")
    _require(_sha256_bytes(_canonical_json_bytes(sources)) == s["sources_sha256"],
             "capture manifest mismatch")


def _verify_gepia2_laml_comparator_v2(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replay v1 unchanged, then check package IDs and GEPIA3 SVG data separately."""
    _require(set(s) == {"sources_sha256", "gepia2", "shiny", "gepia3"}, "unexpected LAML keys")
    _require(entry["target"]["accession"] == "TCGA-LAML", "wrong LAML accession")
    _check_capture_manifest(entry, s, {
        "GTEX_phenotype.gz", "TcgaTargetGTEX_phenotype.txt.gz", "dataset.html",
        "TcgaTargetGtex_rsem_gene_tpm.gz", "TcgaTargetGtex_rsem_gene_tpm.json",
        "gencode.v23.annotation.gene.probemap", "tcga_gtex.rda",
        *(f"{g}.html" for g in _GEPIA2_GENES), *(f"GEPIA3_{g}.html" for g in _GEPIA2_GENES),
    })
    base = s["gepia2"]
    metrics, _ = _verify_gepia2_laml_comparator_v1(entry, base)
    expected = [[sid, "LAML", "LAML_normal_GTEx", "normal"] for sid in sorted(base["combined"])]
    _require(sorted(s["shiny"]) == expected, "UCSCXenaShiny LAML normal ID or label mismatch")
    metrics["shiny_normal_ids"] = len(expected)
    rows = [
        ["GEPIA2 LAML", "173 tumour, 70 normal", "Counts and medians only"],
        ["UCSCXenaShiny LAML", f"{len(expected)} labelled normal", "All match Xena K-562 IDs"],
    ]
    _require(s["gepia3"].keys() == _GEPIA2_GENES.keys(), "GEPIA3 marker mismatch")
    # Displayed tumour median, normal median, log2 fold change and upper tick.
    # These are captured table/axis values, not inferred from sample identities.
    displayed = {
        "HBE1": (["0.2", "11.39", "-10.88"], 12.17),
        "HBG2": (["5.2", "14.02", "-8.44"], 14.95),
        "RPS4Y1": (["7.1", "0.38", "3.72"], 9.51),
    }
    for gene, ensg in _GEPIA2_GENES.items():
        plot = s["gepia3"][gene]
        _require(set(plot) == {"axis", "row", "top", "normal_cy", "tumour_cy"}, "unexpected plot keys")
        _require(plot["axis"] == f"log2(TPM+1) {gene}" and len(plot["row"]) == 6
                 and plot["row"][:3] == [ensg.split(".")[0], gene, "LAML"], "GEPIA3 gene, scale or cohort mismatch")
        normal, tumour, top = plot["normal_cy"], plot["tumour_cy"], plot["top"]
        _require(len(normal) == 70 and len(tumour) == 173, "GEPIA3 point count mismatch")
        _require((plot["row"][3:], top) == displayed[gene], "GEPIA3 median, fold change or axis mismatch")
        _require(all(type(y) in (int, float) and 80 <= y <= 570 for y in normal + tumour),
                 "GEPIA3 plot bounds")
        # Captured SVG baseline y=570, top y=80. The displayed top tick is rounded.
        # Compare order statistics, never assign plotted points to individual IDs.
        observed = sorted((570 - y) * top / 490 for y in normal)
        reference = sorted(math.log2(1 + max(0, 2.0**x - 0.001)) for x in base["log2"][gene].values())
        error = max(abs(a - b) for a, b in zip(observed, reference, strict=True))
        _require(error < 0.005 and float(plot["row"][4]) == round(median(reference), 2),
                 f"{gene}: GEPIA3 normal distribution or median mismatch")
        marker = metrics["markers"][gene]
        marker.update(gepia3_normal_points=len(normal), gepia3_tumour_points=len(tumour),
                      gepia3_displayed_log2fc=float(plot["row"][5]),
                      gepia3_max_abs_log2_error=round(error, 8), gepia3_normal_median_log2=float(plot["row"][4]))
        rows.append([gene, f"{marker['xena_k562_median_tpm']:,.2f} TPM in Xena and GEPIA2",
                     f"GEPIA3 vs Xena, max. difference {error:.2g} on log2(TPM + 1) scale"])
    return metrics, {
        "caption": "GEPIA3 differences compare 70 sorted normal values per gene on the log2(TPM + 1) scale.",
        "headers": ["Group or marker", "Observation", "Comparison"], "rows": rows,
    }


def _verify_gtex_marrow_recount_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check run/sample pairs against the v10 annotation and compare two track catalogues."""
    _require(set(s) == {"sources_sha256", "v10", "recount2", "recount3", "query", "eye", "borzoi", "ntv3"},
             "unexpected GTEx keys")
    _require(entry["target"]["accession"] == "SRP012682", "wrong recount accession")
    _check_capture_manifest(entry, s, {
        "GTEx_Analysis_v10_Annotations_SampleAttributesDS.txt", "rse_gene_bone_marrow.Rdata",
        "gtex.gtex.BONE_MARROW.MD.gz", "query.R", "sample_count_2022.svg", "targets_gtex.txt",
        "functional_tracks_metadata.csv",
    })
    tissue = ("Bone Marrow", "Cells - Leukemia cell line (CML)")
    excluded = set()
    for sid, site, detail, freeze in s["v10"]:
        _require(re.fullmatch(r"K-562-SM-[A-Z0-9]{5}", sid) and (site, detail) == tissue
                 and freeze == "EXCLUDE", "GTEx v10 marrow annotation or freeze mismatch")
        excluded.add(sid)
    _require(len(s["v10"]) == len(excluded) == 217, "v10 missing or duplicate SAMPID")

    runs = {}
    rail_ids = set()
    external = set()
    for study, sid, rail, run, ext, site, detail, freeze in s["recount3"]:
        _require(study == "BONE_MARROW" and sid in excluded and (site, detail) == tissue
                 and freeze == "EXCLUDE", "recount3 annotation mismatch")
        _require(re.fullmatch(r"[0-9]+", rail) and ext == sid + ".1", "recount3 rail or external ID mismatch")
        rail_ids.add(rail)
        # Half the rows lack a run accession. Never join on the literal NA.
        if run != "NA":
            _require(re.fullmatch(r"SRR[0-9]+", run) and run not in runs, "invalid or duplicate run accession")
            runs[run] = sid
        external.add(ext)
    _require(len(s["recount3"]) == len(rail_ids) == len(external) == 204 and len(runs) == 102,
             "recount3 missing or duplicate ID")
    overlap = set()
    for project, sid, run, site, detail, freeze in s["recount2"]:
        _require(project == "SRP012682" and (site, detail) == tissue and freeze == "",
                 "recount2 annotation mismatch")
        _require(run in runs and runs[run] == sid, "recount2 pair absent from recount3")
        overlap.add(run)
    _require(len(s["recount2"]) == len(overlap) == 102, "recount2 missing or duplicate run")

    # Selected source lines only. Never evaluate supplied R or SVG content.
    _require(s["query"] == [
        'TCGAquery_recount2<-function(project, tissue=c()){', 'tissuesGTEx <- c(', '"bone_marrow",',
        'if (tolower(project) == "gtex"){', 'if(t_i%in%tissuesGTEx){',
        'con<-"http://duffel.rail.bio/recount/v2/SRP012682/rse_gene_"',
        'con<-paste0(con,t_i,".Rdata")', 'load(url(con))',
    ], "TCGAbiolinks GTEx path mismatch")
    labels = ["Native", "|", "Leukemia", "cell", "line", "(CML)", "|", "Adult", "|"]
    _require(s["eye"] == [[185.76, "Bone Marrow"]] + [[184.39, word] for word in labels],
             "eyeIntegration chart row mismatch")

    tracks = ["K-562-SM-5KM2I.1", "K-562-SM-7LG4B.1"]
    _require(set(tracks) <= external, "track absent from recount3")
    _require(s["borzoi"] == [[str(i), t, "RNA:bone_marrow", f"recount3/bone_marrow/{t}/coverage.w5"]
                             for i, t in enumerate(tracks, 7537)], "Borzoi target mismatch")
    _require(s["ntv3"] == [[t, "tissue", "bone_marrow", "RNA-seq", "human", "gtex"] for t in tracks],
             "NTv3 track mismatch")
    metrics = {"gtex_v10_excluded_ids": len(excluded), "recount2_runs": len(overlap),
               "recount3_run_accessions": len(runs), "recount3_sample_ids": len(external),
               "shared_run_sample_pairs": len(overlap), "shared_track_ids": tracks}
    return metrics, {
        "caption": "All 102 recount2 sample IDs and run accessions also occur in recount3. The eyeIntegration chart shows labels only.",
        "headers": ["Source", "Selection", "Observation"],
        "rows": [
            ["GTEx v10", "Bone Marrow", f"{len(excluded)} K-562 sample IDs marked EXCLUDE"],
            ["recount2", "SRP012682", f"{len(overlap)} K-562 sample IDs with blank SMAFRZE"],
            ["recount3", "BONE_MARROW", f"{len(external)} K-562 sample IDs marked EXCLUDE"],
            ["TCGAbiolinks", "TCGAquery_recount2", "gtex / bone_marrow selects the SRP012682 file"],
            ["eyeIntegration", "2022 sample chart", "Leukemia cell line (CML) under Bone Marrow"],
            *[["Borzoi and NTv3", t, "RNA:bone_marrow and tissue, bone_marrow"] for t in tracks],
        ],
    }


# ---------------------------------------------------------------------------
# Profile 6: double-log-normalization-v1
# ---------------------------------------------------------------------------
def _solve_double_log1p_alpha(u_vals: list[float], s0: float, ln_b: float) -> float:
    """Solve sum_j expm1(alpha * ln_b * u_j) = s0 for unique alpha > 0."""
    max_u = max(u_vals)
    sum_u = sum(u_vals)
    _require(max_u > 0.0 and sum_u > 0.0, "non-positive expm1(X) values")

    # Because expm1(z) >= z for z >= 0, alpha_lin = s0 / (ln_b * sum_u) satisfies g(alpha_lin) >= 0.
    # Cap initial hi so exp(alpha * ln_b * max_u) never overflows float64.
    lo = 0.0
    hi = min(s0 / (ln_b * sum_u), 40.0 / (ln_b * max_u))

    def _eval(a: float) -> tuple[float, float]:
        f_val = -s0
        df_val = 0.0
        for u in u_vals:
            z = a * ln_b * u
            ez = math.exp(z)
            f_val += math.expm1(z)
            df_val += ln_b * u * ez
        return f_val, df_val

    f_hi, _ = _eval(hi)
    while f_hi < 0.0:
        lo = hi
        hi = min(hi * 2.0, 600.0 / (ln_b * max_u))
        f_hi, _ = _eval(hi)
        _require(hi < 600.0 / (ln_b * max_u) or f_hi >= 0.0, "failed to bracket double-log1p root")

    alpha = 0.5 * (lo + hi)
    for _ in range(80):
        f_val, df_val = _eval(alpha)
        if f_val < 0.0:
            lo = alpha
        else:
            hi = alpha
        if abs(f_val) <= max(1e-12, 1e-13 * s0) and (hi - lo) <= 1e-13 * max(1.0, alpha):
            break
        cand = alpha - f_val / df_val if df_val > 0.0 else 0.5 * (lo + hi)
        if not (lo < cand < hi):
            cand = 0.5 * (lo + hi)
        alpha = cand

    f_final, _ = _eval(alpha)
    _require(abs(f_final) <= max(1e-9, 1e-10 * s0), f"Newton-Raphson did not converge (residual={f_final:.3e})")
    return alpha


def _verify_double_log_normalization_v1(entry: dict[str, Any], s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "double-log-normalization-v1", "slice.profile mismatch")
    if "sources_sha256" in s:
        _require(
            _sha256_bytes(_canonical_json_bytes(entry.get("sources") or [])) == s["sources_sha256"],
            "capture manifest mismatch",
        )

    matrix_path = str(s.get("matrix_path") or "").strip()
    _require(bool(matrix_path), "missing matrix_path")
    log_base = str(s.get("log_base") or "e").strip().lower()
    _require(log_base in ("e", "2", "10"), f"unsupported log_base: {log_base!r}")
    ln_b = 1.0 if log_base == "e" else (math.log(2.0) if log_base == "2" else math.log(10.0))

    s0 = float(s.get("scale_factor_pass1", 0.0))
    s1 = float(s.get("scale_factor_pass2", 0.0))
    _require(math.isfinite(s0) and s0 > 0.0 and math.isfinite(s1) and s1 > 0.0, "scale factors must be finite and > 0")

    total_cells = int(s.get("total_cells", 0))
    total_genes = int(s.get("total_genes", 0))
    total_nonzeros = int(s.get("total_nonzeros", 0))
    _require(total_cells >= 10 and total_genes >= 10 and total_nonzeros >= 10, "invalid declared matrix dimensions")

    cells = list(s.get("cells") or [])
    _require(len(cells) >= 8, "double-log-normalization-v1 requires >= 8 sampled cells")
    _require(len(cells) <= total_cells, "sampled cells exceed total_cells")

    s1_tol = max(1e-9, 1e-11 * s1)
    seen_cids: set[str] = set()
    distinct_ncounts: set[int] = set()
    cells_with_max_ge2 = 0
    raw_checked_cells = 0
    raw_checked_entries = 0

    max_s1_err = 0.0
    max_int_err = 0.0
    max_fwd_err = 0.0
    single_errs: list[float] = []
    table_rows: list[list[Any]] = []

    for rec in cells:
        _require(isinstance(rec, dict), "cell record must be object")
        cid = str(rec.get("cell_id") or "").strip()
        _require(bool(cid) and cid not in seen_cids, f"missing or duplicate cell_id: {cid!r}")
        seen_cids.add(cid)

        nc = rec.get("n_count_rna")
        _require(type(nc) is int and nc >= 10, f"{cid}: n_count_rna must be integer >= 10")
        distinct_ncounts.add(nc)

        x_vals_raw = rec.get("x_values")
        _require(isinstance(x_vals_raw, list) and 5 <= len(x_vals_raw) <= total_genes, f"{cid}: invalid x_values length")
        x_vals: list[float] = []
        for v in x_vals_raw:
            _require(type(v) in (int, float) and math.isfinite(v) and float(v) > 0.0, f"{cid}: non-positive/non-finite x_value")
            x_vals.append(float(v))
        _require(any(abs(v - round(v)) > 1e-4 for v in x_vals), f"{cid}: x_values appear integer-valued, not log-transformed")

        u_vals = [math.expm1(v * ln_b) for v in x_vals]
        s1_obs = sum(u_vals)
        s1_err = abs(s1_obs - s1)
        _require(s1_err <= s1_tol, f"{cid}: expm1(X) row sum {s1_obs:.12f} differs from S1={s1:.12f} by {s1_err:.3e}")
        max_s1_err = max(max_s1_err, s1_err)

        # Single-pass falsification: if X were a single normalize_total(S1)+log1p, u * nc / S1 would be integers
        cell_single_err = max(abs((u * nc / s1) - round(u * nc / s1)) for u in u_vals)
        single_errs.append(cell_single_err)

        # Double-pass Newton-Raphson inversion independent of any provided raw_counts
        alpha = _solve_double_log1p_alpha(u_vals, s0, ln_b)
        c_hat = [math.expm1(alpha * ln_b * u) * (nc / s0) for u in u_vals]
        c_int = [int(round(c)) for c in c_hat]
        _require(all(ci >= 1 for ci in c_int), f"{cid}: recovered non-positive integer count")
        cell_int_err = max(abs(ch - ci) for ch, ci in zip(c_hat, c_int))
        _require(cell_int_err <= 1e-6, f"{cid}: double-pass integer recovery error {cell_int_err:.3e} exceeds 1e-6")
        _require(sum(c_int) == nc, f"{cid}: recovered count sum {sum(c_int)} != deposited n_count_rna {nc}")
        max_int_err = max(max_int_err, cell_int_err)

        if max(c_int) >= 2:
            cells_with_max_ge2 += 1

        if "raw_counts" in rec:
            rc = rec["raw_counts"]
            _require(
                isinstance(rc, list)
                and len(rc) == len(c_int)
                and all(type(v) is int and v >= 1 for v in rc),
                f"{cid}: raw_counts must be positive integer list matching x_values length",
            )
            _require(rc == c_int, f"{cid}: deposited raw_counts disagree with double-log1p recovered integers")
            raw_checked_cells += 1
            raw_checked_entries += len(rc)

        # Forward 2-pass replay from recovered integer counts must reproduce deposited x_values
        y1 = [math.log1p((ci / nc) * s0) / ln_b for ci in c_int]
        y1_sum = sum(y1)
        y2 = [math.log1p((v / y1_sum) * s1) / ln_b for v in y1]
        cell_fwd_err = max(abs(a - b) for a, b in zip(y2, x_vals))
        _require(cell_fwd_err <= 1e-11, f"{cid}: forward double-log1p replay error {cell_fwd_err:.3e} exceeds 1e-11")
        max_fwd_err = max(max_fwd_err, cell_fwd_err)

        if len(table_rows) < 20:
            table_rows.append([
                cid,
                nc,
                len(x_vals),
                f"{s1_obs:.6f}",
                f"{cell_single_err:.4f}",
                f"{cell_int_err:.2e}",
                "Exact match" if "raw_counts" in rec else "Exact nCount sum",
            ])

    _require(len(distinct_ncounts) >= 4, "sampled cells must span >= 4 distinct n_count_rna values")
    _require(cells_with_max_ge2 >= len(cells) // 2, "sampled cells lack non-trivial counts >= 2")
    med_single_err = float(median(single_errs))
    max_single_err = max(single_errs)
    _require(
        max_single_err >= 0.05 and med_single_err >= 0.05,
        f"single-pass inversion error too small (median={med_single_err:.4f}, max={max_single_err:.4f}); matrix may be single-log1p",
    )

    metrics: dict[str, Any] = {
        "matrix_path": matrix_path,
        "log_base": log_base,
        "scale_factor_pass1": s0,
        "scale_factor_pass2": round(s1, 12),
        "total_cells": total_cells,
        "total_genes": total_genes,
        "total_nonzeros": total_nonzeros,
        "verified_cells": len(cells),
        "verified_nonzeros": sum(len(c["x_values"]) for c in cells),
        "raw_counts_matched_cells": raw_checked_cells,
        "raw_counts_matched_entries": raw_checked_entries,
        "max_expm1_row_sum_error": float(f"{max_s1_err:.3e}"),
        "median_single_pass_int_error": round(med_single_err, 4),
        "max_single_pass_int_error": round(max_single_err, 4),
        "max_double_pass_int_error": float(f"{max_int_err:.3e}"),
        "max_forward_replay_error": float(f"{max_fwd_err:.3e}"),
    }
    if isinstance(s.get("identical_matrix_paths"), list):
        metrics["identical_matrix_paths"] = [str(p) for p in s["identical_matrix_paths"]]
    if isinstance(s.get("raw_counts_path"), str) and s["raw_counts_path"].strip():
        metrics["raw_counts_path"] = s["raw_counts_path"].strip()

    evidence_table = {
        "caption": (
            f"Offline verification of {len(cells)} complete cells from {matrix_path} "
            f"(S0={s0:g}, S1={s1:.6f}, log base {log_base}). Single-pass inversion fails "
            f"(median err {med_single_err:.3f}); double-pass Newton-Raphson recovers exact integers matching nCount_RNA."
        ),
        "headers": [
            "Cell ID",
            "nCount_RNA",
            "Nonzero Genes",
            "sum(expm1(X))",
            "1-Pass Int Err",
            "2-Pass Int Err",
            "Raw Count Match",
        ],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Shared helpers for dataset audit profiles 7-12
# ---------------------------------------------------------------------------
_TCGA_PATIENT_RE = re.compile(r"^TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}$")
_TCGA_ALIQUOT_RE = re.compile(r"^TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}-[0-9]{2}[A-Z]-[0-9]{2}[A-Z]-[A-Z0-9]{4}-[0-9]{2}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_GTEX_SAMPID_RE = re.compile(r"^GTEX-[A-Z0-9]{4,5}-[0-9]{4}-SM-[A-Z0-9]{5}$")


def _is_finite_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _check_slice_profile_tag(s: dict[str, Any], expected: str) -> None:
    if "profile" in s:
        _require(s["profile"] == expected, f"slice.profile mismatch: expected {expected!r}, got {s['profile']!r}")
    elif "proposed_profile" in s:
        _require(
            s["proposed_profile"] == expected,
            f"slice.proposed_profile mismatch: expected {expected!r}, got {s['proposed_profile']!r}",
        )


def _ratio_or_inf(num: float, den: float) -> float:
    if den > 0.0:
        return num / den
    return math.inf if num > 0.0 else 0.0


def _log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def _fisher_exact_greater(a: int, b: int, c: int, d: int) -> float:
    """Exact one-sided (upper-tail) Fisher exact test p-value using log-gamma."""
    _require(min(a, b, c, d) >= 0, "Fisher table counts must be non-negative")
    n = a + b + c + d
    r1 = a + b
    c1 = a + c
    hi = min(r1, c1)
    denom = _log_comb(n, r1)
    p = 0.0
    for x in range(a, hi + 1):
        p += math.exp(_log_comb(c1, x) + _log_comb(n - c1, r1 - x) - denom)
    return min(1.0, p)


# ---------------------------------------------------------------------------
# Profile 7: paired-tumour-normal-inversion-v1
# ---------------------------------------------------------------------------
def _verify_paired_tumour_normal_inversion_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "paired-tumour-normal-inversion-v1")

    patient_id = str(s.get("patient_id") or "").strip()
    _require(bool(_TCGA_PATIENT_RE.fullmatch(patient_id)), f"invalid TCGA patient_id: {patient_id!r}")
    cancer = str(s.get("cancer") or "").strip()
    _require(bool(cancer), "missing cancer field")

    min_fc = float(s.get("min_fold_change", 20.0))
    _require(math.isfinite(min_fc) and min_fc >= 20.0, "min_fold_change must be finite and >= 20.0")

    tumour_markers = list(s.get("tumour_markers") or ["CA9", "NDUFA4L2"])
    normal_markers = list(s.get("normal_markers") or ["UMOD", "NPHS2", "SLC12A1", "SLC34A1"])
    _require(len(tumour_markers) >= 2 and len(normal_markers) >= 2, "require >= 2 tumour and >= 2 normal markers")

    expr = s.get("expression_markers")
    _require(isinstance(expr, dict) and len(expr) >= 1, "missing expression_markers")

    # Normalize each matrix into {gene_symbol: (val_01, val_11)}
    matrices: dict[str, dict[str, tuple[float, float]]] = {}
    for mname, mdata in expr.items():
        _require(isinstance(mdata, dict) and len(mdata) >= 2, f"{mname}: invalid marker matrix")
        sample_keys = [k for k in mdata if k.startswith(f"{patient_id}-")]
        if sample_keys:
            # Sample-keyed layout: {sample_id: {gene: val}}
            t_keys = [k for k in sample_keys if re.match(rf"^{re.escape(patient_id)}-01", k)]
            n_keys = [k for k in sample_keys if re.match(rf"^{re.escape(patient_id)}-11", k)]
            _require(len(t_keys) == 1 and len(n_keys) == 1, f"{mname}: require exactly one -01 and one -11 sample")
            t_map, n_map = mdata[t_keys[0]], mdata[n_keys[0]]
            _require(isinstance(t_map, dict) and isinstance(n_map, dict), f"{mname}: sample values must be dicts")
            norm_m: dict[str, tuple[float, float]] = {}
            for g in set(t_map) & set(n_map):
                tv, nv = t_map[g], n_map[g]
                _require(_is_finite_num(tv) and _is_finite_num(nv) and tv >= 0 and nv >= 0, f"{mname}:{g} invalid value")
                norm_m[str(g).split("|", 1)[0]] = (float(tv), float(nv))
            matrices[mname] = norm_m
        else:
            # Gene-keyed layout: {gene|entrez: {sample_id: val}}
            norm_m = {}
            for g_raw, smap in mdata.items():
                _require(isinstance(smap, dict), f"{mname}:{g_raw} sample map must be dict")
                t_keys = [k for k in smap if re.match(rf"^{re.escape(patient_id)}-01", k)]
                n_keys = [k for k in smap if re.match(rf"^{re.escape(patient_id)}-11", k)]
                _require(len(t_keys) == 1 and len(n_keys) == 1, f"{mname}:{g_raw} require one -01 and one -11 sample")
                tv, nv = smap[t_keys[0]], smap[n_keys[0]]
                _require(_is_finite_num(tv) and _is_finite_num(nv) and tv >= 0 and nv >= 0, f"{mname}:{g_raw} invalid value")
                norm_m[str(g_raw).split("|", 1)[0]] = (float(tv), float(nv))
            matrices[mname] = norm_m

    computed_fc: dict[str, float] = {}
    marker_summary: dict[str, dict[str, Any]] = {}
    table_rows: list[list[Any]] = []
    min_tumour_fc_seen = math.inf
    min_normal_fc_seen = math.inf

    for mname in sorted(matrices):
        mmap = matrices[mname]
        m_out: dict[str, Any] = {}
        for g in tumour_markers:
            _require(g in mmap, f"{mname}: missing tumour marker {g}")
            v01, v11 = mmap[g]
            fc = _ratio_or_inf(v11, v01)
            _require(fc >= min_fc, f"{mname}:{g} tumour inversion -11/-01={fc:.2f} below {min_fc}x")
            min_tumour_fc_seen = min(min_tumour_fc_seen, fc)
            computed_fc[f"{mname}_11A_over_01A_{g}"] = fc
            m_out[g] = {"01A": v01, "11A": v11, "fc_11A_over_01A": None if math.isinf(fc) else round(fc, 2)}
            table_rows.append([
                mname, g, "Tumour (-11/-01)", f"{v01:,.2f}", f"{v11:,.2f}",
                "inf (0 in -01A)" if math.isinf(fc) else f"{fc:,.2f}x",
            ])
        for g in normal_markers:
            _require(g in mmap, f"{mname}: missing normal marker {g}")
            v01, v11 = mmap[g]
            fc = _ratio_or_inf(v01, v11)
            _require(fc >= min_fc, f"{mname}:{g} normal inversion -01/-11={fc:.2f} below {min_fc}x")
            min_normal_fc_seen = min(min_normal_fc_seen, fc)
            computed_fc[f"{mname}_01A_over_11A_{g}"] = fc
            m_out[g] = {"01A": v01, "11A": v11, "fc_01A_over_11A": None if math.isinf(fc) else round(fc, 2)}
            table_rows.append([
                mname, g, "Normal (-01/-11)", f"{v01:,.2f}", f"{v11:,.2f}",
                "inf (0 in -11A)" if math.isinf(fc) else f"{fc:,.2f}x",
            ])
        marker_summary[mname] = m_out

    # Cross-check any reported fold_changes in slice against recomputed ratios
    rep_fcs = s.get("fold_changes")
    if isinstance(rep_fcs, dict):
        for fk, fval in rep_fcs.items():
            _require(_is_finite_num(fval), f"fold_changes[{fk}] must be finite")
            _require(fk in computed_fc, f"fold_changes[{fk}] does not match any verified marker ratio")
            cval = computed_fc[fk]
            _require(math.isfinite(cval), f"fold_changes[{fk}] reported finite but recomputed is infinite")
            tol = max(0.05, 0.005 * cval)
            _require(abs(float(fval) - cval) <= tol, f"fold_changes[{fk}]={fval} != recomputed {cval:.4f}")

    dna = s.get("dna_context")
    dna_metrics: dict[str, Any] = {}
    if isinstance(dna, dict):
        purity = dna.get("absolute_purity")
        if purity is not None:
            _require(_is_finite_num(purity) and 0.0 < float(purity) <= 1.0, "dna_context.absolute_purity must be in (0, 1]")
            dna_metrics["absolute_purity"] = float(purity)
        if dna.get("vhl_status") is not None:
            vhl_st = str(dna["vhl_status"]).strip()
            _require(bool(vhl_st), "empty dna_context.vhl_status")
            dna_metrics["vhl_status"] = vhl_st
        if dna.get("vhl_mutation_types") is not None:
            dna_metrics["vhl_mutation_types"] = str(dna["vhl_mutation_types"]).strip()

    metrics: dict[str, Any] = {
        "patient_id": patient_id,
        "cancer": cancer,
        "matrices_verified": sorted(matrices),
        "tumour_markers": tumour_markers,
        "normal_markers": normal_markers,
        "min_fold_change_threshold": min_fc,
        "min_tumour_marker_fc_11_over_01": None if math.isinf(min_tumour_fc_seen) else round(min_tumour_fc_seen, 2),
        "min_normal_marker_fc_01_over_11": None if math.isinf(min_normal_fc_seen) else round(min_normal_fc_seen, 2),
        "reported_fold_changes_checked": len(rep_fcs) if isinstance(rep_fcs, dict) else 0,
        "markers": marker_summary,
    }
    if dna_metrics:
        metrics["dna_context"] = dna_metrics
    if type(s.get("gdc_46_annotation_count")) is int:
        metrics["gdc_46_annotation_count"] = s["gdc_46_annotation_count"]

    evidence_table = {
        "caption": (
            f"Symmetric tumour/normal marker inversion for {patient_id} ({cancer}) across "
            f"{', '.join(sorted(matrices))}. Every tumour marker exceeds {min_fc:g}x in -11/-01 "
            f"and every normal marker exceeds {min_fc:g}x in -01/-11."
        ),
        "headers": ["Matrix", "Marker", "Expected Direction", "-01A (Labelled Tumour)", "-11A (Labelled Normal)", "Inversion Ratio"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 8: cross-mirror-aliquot-divergence-v1
# ---------------------------------------------------------------------------
def _verify_cross_mirror_aliquot_divergence_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "cross-mirror-aliquot-divergence-v1")

    aliquots = list(s.get("aliquots") or [])
    _require(len(aliquots) == 2 and len(set(aliquots)) == 2, "aliquots must contain 2 distinct TCGA barcodes")
    for alq in aliquots:
        _require(isinstance(alq, str) and bool(_TCGA_ALIQUOT_RE.fullmatch(alq)), f"invalid TCGA aliquot barcode: {alq!r}")
    plate = str(s.get("plate") or "").strip()
    portion = str(s.get("portion") or "").strip()
    _require(bool(plate) and bool(portion), "missing plate or portion")
    for alq in aliquots:
        parts = alq.split("-")
        _require(parts[4] == portion and parts[5] == plate, f"{alq} does not match portion={portion} plate={plate}")

    focal_alq, neigh_alq = aliquots[0], aliquots[1]
    focal_pat = "-".join(focal_alq.split("-")[:3])
    neigh_pat = "-".join(neigh_alq.split("-")[:3])
    focal_num = focal_pat.split("-")[2]
    neigh_num = neigh_pat.split("-")[2]

    # Panel correlation check: self-r < 0.70 while cohort median >= 0.90
    panel = s.get("panel237_gdc_vs_ebpp_pearson")
    _require(isinstance(panel, dict), "missing panel237_gdc_vs_ebpp_pearson")
    focal_sample15 = "-".join(focal_alq.split("-")[:4])[:15]
    neigh_sample15 = "-".join(neigh_alq.split("-")[:4])[:15]
    _require(focal_sample15 in panel and neigh_sample15 in panel, "panel correlation missing focal/neighbour sample")
    cohort_med_keys = [k for k in panel if k.startswith("cohort_median")]
    _require(len(cohort_med_keys) == 1, "panel correlation must include exactly one cohort_median key")
    r_self_panel = panel[focal_sample15]
    r_neigh_panel = panel[neigh_sample15]
    r_cohort_med = panel[cohort_med_keys[0]]
    _require(
        all(_is_finite_num(v) and -1.0 <= float(v) <= 1.0 for v in (r_self_panel, r_neigh_panel, r_cohort_med)),
        "panel correlations must be finite in [-1, 1]",
    )
    _require(float(r_self_panel) < 0.70, f"focal self-correlation {r_self_panel} is not < 0.70")
    _require(float(r_cohort_med) >= 0.90, f"cohort median {r_cohort_med} is not >= 0.90")

    # Full-transcriptome 2x2 correlation check: r(mirrorA_i, mirrorB_j) > r(mirrorA_i, mirrorB_i)
    corr2x2 = s.get("full17407_log2_corr_2x2")
    _require(isinstance(corr2x2, dict), "missing full17407_log2_corr_2x2")
    k_self = f"gdc_{focal_num}_vs_eb_{focal_num}"
    k_cross = f"gdc_{focal_num}_vs_eb_{neigh_num}"
    k_same_mirror = f"gdc_{focal_num}_vs_gdc_{neigh_num}"
    k_neigh_self = f"gdc_{neigh_num}_vs_eb_{neigh_num}"
    for rk in (k_self, k_cross, k_same_mirror, k_neigh_self):
        _require(rk in corr2x2 and _is_finite_num(corr2x2[rk]) and -1.0 <= float(corr2x2[rk]) <= 1.0, f"invalid {rk}")
    r_self_full = float(corr2x2[k_self])
    r_cross_full = float(corr2x2[k_cross])
    r_same_gdc = float(corr2x2[k_same_mirror])
    r_neigh_full = float(corr2x2[k_neigh_self])
    _require(
        r_cross_full > r_self_full,
        f"cross-neighbour correlation {r_cross_full} does not exceed self-correlation {r_self_full}",
    )
    _require(
        r_same_gdc > r_self_full,
        f"same-mirror neighbour correlation {r_same_gdc} does not exceed self-correlation {r_self_full}",
    )

    # Orthogonal sex and lineage marker shift
    clin_sex = s.get("clinical_sex")
    _require(isinstance(clin_sex, dict) and focal_pat in clin_sex and neigh_pat in clin_sex, "missing clinical_sex")
    f_sex = str(clin_sex[focal_pat]).strip().upper()
    n_sex = str(clin_sex[neigh_pat]).strip().upper()
    _require(f_sex in ("FEMALE", "MALE") and n_sex in ("FEMALE", "MALE") and f_sex != n_sex, "expected opposite-sex pair")

    markers = s.get("markers")
    _require(isinstance(markers, dict), "missing markers")
    req_markers = ("XIST", "RPS4Y1", "KDM5D", "CA9", "KIT", "SLC12A1", "CDH16")
    for g in req_markers:
        _require(g in markers and isinstance(markers[g], dict), f"missing marker {g}")
        for mk in (f"eb_{focal_num}_rsem", f"eb_{neigh_num}_rsem", f"gdc_{focal_num}_cpm", f"gdc_{neigh_num}_cpm"):
            _require(mk in markers[g] and _is_finite_num(markers[g][mk]) and float(markers[g][mk]) >= 0.0, f"invalid {g}.{mk}")

    def _mv(g: str, mk: str) -> float:
        return float(markers[g][mk])

    # Confirm focal matches its clinical sex in EB++ and flips toward opposite-sex neighbour in GDC
    if f_sex == "FEMALE":
        _require(_mv("XIST", f"eb_{focal_num}_rsem") > 100.0 * max(_mv("XIST", f"eb_{neigh_num}_rsem"), 1e-6),
                 "EB++ focal XIST does not match FEMALE clinical sex")
        _require(_mv("RPS4Y1", f"eb_{focal_num}_rsem") < 5.0 and _mv("KDM5D", f"eb_{focal_num}_rsem") < 5.0,
                 "EB++ focal Y markers not low for FEMALE")
        _require(_mv("XIST", f"gdc_{focal_num}_cpm") <= 20.0, "GDC focal XIST did not drop sharply")
        _require(_mv("RPS4Y1", f"gdc_{focal_num}_cpm") >= 50.0 and _mv("KDM5D", f"gdc_{focal_num}_cpm") >= 50.0,
                 "GDC focal Y markers did not surge to male level")
    else:
        _require(_mv("RPS4Y1", f"eb_{focal_num}_rsem") >= 50.0 and _mv("XIST", f"eb_{focal_num}_rsem") < 20.0,
                 "EB++ focal markers do not match MALE clinical sex")
        _require(_mv("XIST", f"gdc_{focal_num}_cpm") >= 50.0, "GDC focal XIST did not surge to female level")

    # Confirm ccRCC / non-ccRCC lineage flip between EB++ and GDC using unit-invariant within-sample ratios
    _require(_mv("CA9", f"eb_{focal_num}_rsem") < 5.0 and _mv("CA9", f"gdc_{focal_num}_cpm") >= 50.0,
             "CA9 did not flip from low (EB++) to high (GDC)")
    lineage_ratio_shifts: dict[str, dict[str, float | None]] = {}
    for ng in ("KIT", "SLC12A1", "CDH16"):
        eb_focal_ratio = _ratio_or_inf(_mv(ng, f"eb_{focal_num}_rsem"), _mv("CA9", f"eb_{focal_num}_rsem"))
        gdc_focal_ratio = _ratio_or_inf(_mv(ng, f"gdc_{focal_num}_cpm"), _mv("CA9", f"gdc_{focal_num}_cpm"))
        focal_shift = _ratio_or_inf(eb_focal_ratio, gdc_focal_ratio)
        _require(
            focal_shift > 100.0,
            f"lineage marker {ng}/CA9 within-sample fold-shift across mirrors ({focal_shift:.2f}x) is not > 100.0x",
        )
        eb_neigh_ratio = _ratio_or_inf(_mv(ng, f"eb_{neigh_num}_rsem"), _mv("CA9", f"eb_{neigh_num}_rsem"))
        gdc_neigh_ratio = _ratio_or_inf(_mv(ng, f"gdc_{neigh_num}_cpm"), _mv("CA9", f"gdc_{neigh_num}_cpm"))
        neigh_shift = _ratio_or_inf(eb_neigh_ratio, gdc_neigh_ratio)
        _require(
            neigh_shift < 20.0,
            f"concordant neighbour {ng}/CA9 within-sample fold-shift across mirrors ({neigh_shift:.2f}x) is not < 20.0x",
        )
        lineage_ratio_shifts[ng] = {
            "focal_eb_over_ca9": None if math.isinf(eb_focal_ratio) else round(eb_focal_ratio, 4),
            "focal_gdc_over_ca9": None if math.isinf(gdc_focal_ratio) else round(gdc_focal_ratio, 6),
            "focal_fold_shift": None if math.isinf(focal_shift) else round(focal_shift, 2),
            "neighbour_eb_over_ca9": None if math.isinf(eb_neigh_ratio) else round(eb_neigh_ratio, 6),
            "neighbour_gdc_over_ca9": None if math.isinf(gdc_neigh_ratio) else round(gdc_neigh_ratio, 6),
            "neighbour_fold_shift": None if math.isinf(neigh_shift) else round(neigh_shift, 2),
        }

    # Dual legacy UUID provenance check
    dual_uuids = s.get("recount3_legacy_dual_uuids")
    uuid_count = 0
    if isinstance(dual_uuids, dict):
        all_uuids: set[str] = set()
        for alq in aliquots:
            ulist = dual_uuids.get(alq)
            _require(isinstance(ulist, list) and len(ulist) >= 2, f"{alq}: expected >= 2 legacy UUIDs")
            for u in ulist:
                _require(isinstance(u, str) and bool(_UUID_RE.fullmatch(u)) and u not in all_uuids, f"invalid/dup UUID {u!r}")
                all_uuids.add(u)
        uuid_count = len(all_uuids)

    table_rows: list[list[Any]] = [
        ["Panel 237 r (self vs median)", f"{float(r_self_panel):.4f}", f"median {float(r_cohort_med):.4f}", f"{float(r_neigh_panel):.4f}", "Below 0.70"],
        ["Full 17,407 r (GDC focal vs EB++)", f"{r_self_full:.4f} (self)", f"{r_cross_full:.4f} (vs {neigh_num})", f"{r_same_gdc:.4f} (GDC vs GDC)", f"+{r_cross_full - r_self_full:.4f} cross"],
    ]
    for g in req_markers:
        status_note = "Shift verified"
        if g in lineage_ratio_shifts:
            fs = lineage_ratio_shifts[g]["focal_fold_shift"]
            ns = lineage_ratio_shifts[g]["neighbour_fold_shift"]
            fs_txt = "inf" if fs is None else f"{fs:,.0f}x"
            ns_txt = "inf" if ns is None else f"{ns:.2f}x"
            status_note = f"CA9 ratio shift {fs_txt} (neigh {ns_txt})"
        table_rows.append([
            f"{g} marker",
            f"EB { _mv(g, f'eb_{focal_num}_rsem'):,.2f}",
            f"EB { _mv(g, f'eb_{neigh_num}_rsem'):,.2f}",
            f"GDC { _mv(g, f'gdc_{focal_num}_cpm'):,.2f} / { _mv(g, f'gdc_{neigh_num}_cpm'):,.2f}",
            status_note,
        ])

    metrics: dict[str, Any] = {
        "focal_aliquot": focal_alq,
        "neighbour_aliquot": neigh_alq,
        "plate": plate,
        "portion": portion,
        "panel_self_pearson": float(r_self_panel),
        "panel_neighbour_pearson": float(r_neigh_panel),
        "panel_cohort_median_pearson": float(r_cohort_med),
        "full_gdc_focal_vs_eb_focal": r_self_full,
        "full_gdc_focal_vs_eb_neighbour": r_cross_full,
        "full_gdc_focal_vs_gdc_neighbour": r_same_gdc,
        "full_gdc_neighbour_vs_eb_neighbour": r_neigh_full,
        "cross_minus_self_full_r": round(r_cross_full - r_self_full, 4),
        "lineage_ca9_ratio_shifts": lineage_ratio_shifts,
        "legacy_dual_uuid_count": uuid_count,
    }
    evidence_table = {
        "caption": (
            f"Cross-mirror divergence for {focal_alq} (plate {plate}, {f_sex}) vs neighbour {neigh_alq} ({n_sex}). "
            f"Panel r={float(r_self_panel):.4f} vs cohort median {float(r_cohort_med):.4f}; "
            f"full-matrix cross r={r_cross_full:.4f} > self r={r_self_full:.4f}."
        ),
        "headers": ["Check", f"Focal ({focal_num})", f"Neighbour ({neigh_num})", "Cross / GDC Comparison", "Status"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 9: unredacted-duplicate-patient-v1
# ---------------------------------------------------------------------------
def _verify_unredacted_duplicate_patient_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "unredacted-duplicate-patient-v1")

    pairs = list(s.get("same_patient_pairs") or [])
    _require(len(pairs) >= 1, "same_patient_pairs cannot be empty")

    min_biopsy_r = float(s.get("min_same_cancer_corr", 0.98))
    _require(0.90 <= min_biopsy_r < 1.0, "min_same_cancer_corr must be in [0.90, 1.0)")

    same_cancer_verified = 0
    cross_cancer_verified = 0
    table_rows: list[list[Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for idx, p in enumerate(pairs):
        _require(isinstance(p, dict), f"pair[{idx}] must be an object")
        canon = str(p.get("canonical_patient_id") or "").strip()
        linked = str(p.get("linked_patient_id") or "").strip()
        _require(bool(_TCGA_PATIENT_RE.fullmatch(canon)) and bool(_TCGA_PATIENT_RE.fullmatch(linked)),
                 f"pair[{idx}]: invalid TCGA patient barcodes ({canon!r}, {linked!r})")
        _require(canon != linked, f"pair[{idx}]: canonical and linked barcodes must be distinct")
        _require(canon.split("-")[1] != linked.split("-")[1],
                 f"pair[{idx}]: expected distinct Tissue Source Sites ({canon}, {linked})")
        pkey = (min(canon, linked), max(canon, linked))
        _require(pkey not in seen_pairs, f"pair[{idx}]: duplicate pair {pkey}")
        seen_pairs.add(pkey)

        cancers = list(p.get("cancers") or [])
        _require(len(cancers) == 2 and all(isinstance(c, str) and bool(c.strip()) for c in cancers),
                 f"pair[{idx}]: cancers must list 2 cohort IDs")

        gdc_class = str(p.get("gdc_classification") or "").strip()
        gdc_cat = str(p.get("gdc_category") or "").strip()
        gdc_notes = str(p.get("gdc_notes") or "").strip()
        _require(bool(gdc_class and gdc_cat and gdc_notes), f"pair[{idx}]: missing GDC annotation fields")
        canon_suffix = canon.split("-", 1)[1]
        linked_suffix = linked.split("-", 1)[1]
        cites_partner = (canon in gdc_notes or canon_suffix in gdc_notes or linked in gdc_notes or linked_suffix in gdc_notes)
        _require(cites_partner, f"pair[{idx}]: gdc_notes must cite a partner patient barcode")
        _require(bool(re.search(r"matches|same patient|duplicate", gdc_notes, re.I)),
                 f"pair[{idx}]: gdc_notes lacks same-patient / duplicate wording")

        present_in = list(p.get("present_in") or [])
        _require("GDC_STAR_Counts" in present_in and len(present_in) >= 2,
                 f"pair[{idx}]: must remain active in GDC_STAR_Counts and >= 2 matrices")

        ptype = str(p.get("pair_type") or "").strip()
        corr_str = "N/A (cross-cancer)"
        if ptype == "same_cancer_stacked_biopsy" or cancers[0] == cancers[1]:
            gdc_r = p.get("gdc_60660_pearson_log2cpm")
            eb_r = p.get("ebpp_20531_pearson_log2")
            eb_rho = p.get("ebpp_20531_spearman")
            _require(_is_finite_num(gdc_r) and min_biopsy_r <= float(gdc_r) <= 1.0,
                     f"pair[{idx}]: gdc_60660_pearson_log2cpm {gdc_r!r} below {min_biopsy_r}")
            _require(_is_finite_num(eb_r) and min_biopsy_r <= float(eb_r) <= 1.0,
                     f"pair[{idx}]: ebpp_20531_pearson_log2 {eb_r!r} below {min_biopsy_r}")
            _require(_is_finite_num(eb_rho) and (min_biopsy_r - 0.01) <= float(eb_rho) <= 1.0,
                     f"pair[{idx}]: ebpp_20531_spearman {eb_rho!r} below {min_biopsy_r - 0.01}")
            if isinstance(p.get("os_days"), dict):
                os_d = p["os_days"]
                _require(canon in os_d and linked in os_d and "delta_days" in os_d,
                         f"pair[{idx}]: incomplete os_days")
                _require(abs(int(os_d[canon]) - int(os_d[linked])) == int(os_d["delta_days"]),
                         f"pair[{idx}]: os_days delta mismatch")
            corr_str = f"GDC r={float(gdc_r):.4f}; EB r={float(eb_r):.4f}"
            same_cancer_verified += 1
        else:
            ages = p.get("ages")
            if isinstance(ages, dict):
                _require(canon in ages and linked in ages, f"pair[{idx}]: ages missing barcode")
                _require(all(_is_finite_num(ages[k]) and 0 < float(ages[k]) < 130 for k in (canon, linked)),
                         f"pair[{idx}]: invalid patient ages")
            cross_cancer_verified += 1

        table_rows.append([
            f"{canon} / {linked}",
            " + ".join(cancers),
            f"{gdc_class}: {gdc_cat}",
            corr_str,
            f"{len(present_in)} matrices",
        ])

    _require(same_cancer_verified >= 1, "require at least 1 same-cancer biopsy pair exceeding correlation threshold")

    metrics = {
        "total_pairs": len(pairs),
        "same_cancer_verified_pairs": same_cancer_verified,
        "cross_cancer_verified_pairs": cross_cancer_verified,
        "min_same_cancer_corr_threshold": min_biopsy_r,
    }
    evidence_table = {
        "caption": (
            f"Verified {len(pairs)} unredacted multi-ID same-patient pairs cited in live GDC annotations "
            f"({same_cancer_verified} same-cancer with r >= {min_biopsy_r:.2f}, {cross_cancer_verified} cross-cancer)."
        ),
        "headers": ["Patient Barcode Pair", "Cohorts", "GDC Annotation", "Transcriptome Similarity", "Active In"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 10: batch-cross-contamination-v1
# ---------------------------------------------------------------------------
def _verify_batch_cross_contamination_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "batch-cross-contamination-v1")

    n_total = s.get("n_rnaseq_samples")
    _require(type(n_total) is int and n_total >= 100, "n_rnaseq_samples must be integer >= 100")

    ox = s.get("opposite_sex_outliers")
    _require(isinstance(ox, dict), "missing opposite_sex_outliers")
    f_hits = ox.get("female_y_ge_2p0")
    m_hits = ox.get("male_non_testis_xist_ge_3p5")
    k_hits = ox.get("total")
    _require(type(f_hits) is int and type(m_hits) is int and type(k_hits) is int, "outlier counts must be integers")
    _require(f_hits >= 0 and m_hits >= 0 and k_hits == f_hits + m_hits and 1 <= k_hits < n_total,
             "outlier totals inconsistent")

    hotspots = ox.get("hotspot_batches")
    _require(isinstance(hotspots, dict) and len(hotspots) >= 1, "hotspot_batches cannot be empty")
    min_or = 10.0
    max_p = 1e-4
    recomputed_batches: dict[str, dict[str, Any]] = {}
    table_rows: list[list[Any]] = []
    max_or_seen = 0.0
    min_p_seen = 1.0

    for bname in sorted(hotspots):
        bd = hotspots[bname]
        _require(isinstance(bd, dict), f"{bname}: batch record must be dict")
        a = bd.get("hits")
        btot = bd.get("total")
        rep_or = bd.get("OR")
        rep_p = bd.get("p")
        _require(type(a) is int and type(btot) is int and 1 <= a <= btot < n_total, f"{bname}: invalid hits/total")
        _require(_is_finite_num(rep_or) and float(rep_or) > 0, f"{bname}: invalid reported OR")
        _require(_is_finite_num(rep_p) and 0.0 < float(rep_p) <= 1.0, f"{bname}: invalid reported p")
        b = btot - a
        c = k_hits - a
        d = (n_total - btot) - c
        _require(min(a, b, c, d) >= 0 and b * c > 0, f"{bname}: degenerate 2x2 table")
        or_calc = (a * d) / (b * c)
        p_calc = _fisher_exact_greater(a, b, c, d)

        _require(abs(or_calc - float(rep_or)) <= max(0.15, 0.01 * or_calc),
                 f"{bname}: reported OR={rep_or} != recomputed OR={or_calc:.3f}")
        _require(0.95 <= (p_calc / float(rep_p)) <= 1.05,
                 f"{bname}: reported p={rep_p:.3e} != recomputed Fisher p={p_calc:.3e}")
        _require(or_calc >= min_or, f"{bname}: Fisher OR {or_calc:.2f} below {min_or}")
        _require(p_calc < max_p, f"{bname}: Fisher p {p_calc:.3e} not < {max_p}")

        max_or_seen = max(max_or_seen, or_calc)
        min_p_seen = min(min_p_seen, p_calc)
        recomputed_batches[bname] = {
            "hits": a, "total": btot,
            "fisher_or": round(or_calc, 2),
            "fisher_p": float(f"{p_calc:.3e}"),
        }
        table_rows.append([
            "Hotspot Batch", bname, f"{a} / {btot}", f"OR = {or_calc:.1f}", f"p = {p_calc:.2e}",
        ])

    # 2x2 foreign-organ co-processing elevation check
    grid = s.get("pancreas_pure12_2x2")
    req_cells = ("GE_0_NA_0", "GE_0_NA_1", "GE_1_NA_0", "GE_1_NA_1")
    _require(isinstance(grid, dict) and all(ck in grid for ck in req_cells), "missing pancreas_pure12_2x2 cells")
    non_panc_n = 0
    for ck in req_cells:
        cell = grid[ck]
        _require(isinstance(cell, dict), f"{ck}: must be object")
        cn = cell.get("n")
        nf = cell.get("n_frac_ge_0p1pct")
        nm = cell.get("n_med_ge_4")
        pf = cell.get("pct_frac_ge_0p1pct")
        pm = cell.get("pct_med_ge_4")
        med_v = cell.get("med_log2cpm")
        _require(type(cn) is int and cn >= 100, f"{ck}: invalid n")
        _require(type(nf) is int and 0 <= nf <= cn and type(nm) is int and 0 <= nm <= cn, f"{ck}: invalid numerator counts")
        _require(all(_is_finite_num(v) and float(v) >= 0.0 for v in (pf, pm, med_v)), f"{ck}: invalid numeric metrics")
        calc_pf = 100.0 * nf / cn
        calc_pm = 100.0 * nm / cn
        _require(abs(calc_pf - float(pf)) <= 0.002, f"{ck}: pct_frac_ge_0p1pct {pf} != {calc_pf:.4f}")
        _require(abs(calc_pm - float(pm)) <= 0.002, f"{ck}: pct_med_ge_4 {pm} != {calc_pm:.4f}")
        non_panc_n += cn
    _require(non_panc_n <= n_total, f"2x2 non-Pancreas sum ({non_panc_n}) exceeds n_rnaseq_samples ({n_total})")

    # Verify strict monotonic median elevation and >=5x dual-exposure elevation on severe bleed rates
    m00 = float(grid["GE_0_NA_0"]["med_log2cpm"])
    m01 = float(grid["GE_0_NA_1"]["med_log2cpm"])
    m10 = float(grid["GE_1_NA_0"]["med_log2cpm"])
    m11 = float(grid["GE_1_NA_1"]["med_log2cpm"])
    _require(m00 < m01 < m10 < m11, f"2x2 medians not strictly ordered ({m00}, {m01}, {m10}, {m11})")

    p00_frac = 100.0 * grid["GE_0_NA_0"]["n_frac_ge_0p1pct"] / grid["GE_0_NA_0"]["n"]
    p10_frac = 100.0 * grid["GE_1_NA_0"]["n_frac_ge_0p1pct"] / grid["GE_1_NA_0"]["n"]
    p11_frac = 100.0 * grid["GE_1_NA_1"]["n_frac_ge_0p1pct"] / grid["GE_1_NA_1"]["n"]
    dual_vs_clean_frac = _ratio_or_inf(p11_frac, p00_frac)
    cond_na_frac = _ratio_or_inf(p11_frac, p10_frac)
    _require(dual_vs_clean_frac >= 5.0, f"dual-vs-clean severe bleed ratio {dual_vs_clean_frac:.2f}x below 5.0x")
    _require(cond_na_frac >= 1.5, f"conditional extraction bleed ratio {cond_na_frac:.2f}x below 1.5x")

    p00_med4 = 100.0 * grid["GE_0_NA_0"]["n_med_ge_4"] / grid["GE_0_NA_0"]["n"]
    p11_med4 = 100.0 * grid["GE_1_NA_1"]["n_med_ge_4"] / grid["GE_1_NA_1"]["n"]
    dual_vs_clean_med4 = _ratio_or_inf(p11_med4, p00_med4)
    _require(dual_vs_clean_med4 >= 5.0, f"dual-vs-clean med>=4 ratio {dual_vs_clean_med4:.2f}x below 5.0x")

    for ck in req_cells:
        cell = grid[ck]
        table_rows.append([
            "Pancreas 2x2", ck, f"n={cell['n']:,}",
            f"med {float(cell['med_log2cpm']):.3f}",
            f">=0.1%: {float(cell['pct_frac_ge_0p1pct']):.3f}%",
        ])

    # Exemplar dual-signature bleeds
    exemplars = list(s.get("exemplar_dual_bleeds") or [])
    _require(len(exemplars) >= 1, "exemplar_dual_bleeds cannot be empty")
    for ex in exemplars:
        _require(isinstance(ex, dict), "exemplar must be object")
        sid = str(ex.get("sampid") or "").strip()
        _require(bool(_GTEX_SAMPID_RE.fullmatch(sid)), f"invalid GTEx SAMPID: {sid!r}")
        sex = ex.get("sex")
        _require(sex in (1, 2), f"{sid}: sex must be 1 or 2")
        _require(bool(str(ex.get("smgebtch") or "").strip()) and bool(str(ex.get("smnabtch") or "").strip()),
                 f"{sid}: missing batch IDs")
        if sex == 1:
            _require(_is_finite_num(ex.get("xist_log2cpm1")) and float(ex["xist_log2cpm1"]) >= 3.5,
                     f"{sid}: male exemplar missing elevated XIST")
        else:
            _require(_is_finite_num(ex.get("y_core_log2cpm1")) and float(ex["y_core_log2cpm1"]) >= 2.0,
                     f"{sid}: female exemplar missing elevated Y-core")
        pct_fields = [float(v) for k, v in ex.items() if k.endswith("_pct") and _is_finite_num(v)]
        _require(bool(pct_fields) and max(pct_fields) >= 1.0, f"{sid}: missing foreign-organ % >= 1.0")

    metrics = {
        "gtex_release": str(s.get("gtex_release") or ""),
        "n_rnaseq_samples": n_total,
        "opposite_sex_outliers_total": k_hits,
        "female_y_outliers": f_hits,
        "male_xist_outliers": m_hits,
        "hotspot_batch_count": len(recomputed_batches),
        "hotspot_batches": recomputed_batches,
        "max_fisher_or": round(max_or_seen, 2),
        "min_fisher_p": float(f"{min_p_seen:.3e}"),
        "non_pancreas_2x2_n": non_panc_n,
        "dual_vs_clean_frac_ge_0p1pct_ratio": round(dual_vs_clean_frac, 2),
        "conditional_extraction_frac_ge_0p1pct_ratio": round(cond_na_frac, 2),
        "dual_vs_clean_med_ge_4_ratio": round(dual_vs_clean_med4, 2),
        "exemplar_count": len(exemplars),
    }
    evidence_table = {
        "caption": (
            f"Exact one-sided Fisher tests for {k_hits} opposite-sex outliers across N={n_total:,} samples "
            f"(max OR={max_or_seen:.1f}, min p={min_p_seen:.2e}) plus 2x2 Pancreas bleed elevation "
            f"({dual_vs_clean_frac:.1f}x severe bleed ratio for dual vs unexposed batches)."
        ),
        "headers": ["Category", "Batch / Stratum", "Count", "Primary Statistic", "Tail / Bleed Metric"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 11: matrix-na-neg-and-redaction-leak-v1
# ---------------------------------------------------------------------------
def _verify_matrix_na_neg_and_redaction_leak_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "matrix-na-neg-and-redaction-leak-v1")

    file_md5 = str(s.get("file_md5") or "").strip().lower()
    _require(bool(_MD5_RE.fullmatch(file_md5)), f"invalid file_md5: {file_md5!r}")

    dims = s.get("dims")
    _require(
        isinstance(dims, list) and len(dims) == 2 and all(type(x) is int and x >= 10 for x in dims),
        "dims must be [n_genes, n_samples] integers >= 10",
    )
    n_genes, n_samples = dims[0], dims[1]
    total_cells = n_genes * n_samples

    cc = s.get("cell_counts")
    _require(isinstance(cc, dict), "missing cell_counts")
    for k in ("NA", "negative_lt_0", "zero", "Inf", "le_minus1_log2_NaN_crash", "lt_minus1"):
        _require(type(cc.get(k)) is int and cc[k] >= 0, f"cell_counts.{k} must be non-negative int")
    _require(cc["NA"] >= 1 and cc["negative_lt_0"] >= 1, "expected NA >= 1 and negative_lt_0 >= 1")
    _require(cc["NA"] + cc["negative_lt_0"] + cc["zero"] + cc["Inf"] <= total_cells,
             "cell_counts sum exceeds matrix total cells")

    pct_checks = (
        ("NA", "pct_NA", 0.005),
        ("negative_lt_0", "pct_negative_lt_0", 0.005),
        ("zero", "pct_zero", 0.01),
        ("le_minus1_log2_NaN_crash", "pct_le_minus1", 0.001),
    )
    for cnt_key, pct_key, tol in pct_checks:
        rep_pct = cc.get(pct_key)
        _require(_is_finite_num(rep_pct), f"missing/invalid cell_counts.{pct_key}")
        calc_pct = 100.0 * cc[cnt_key] / total_cells
        _require(abs(calc_pct - float(rep_pct)) <= tol,
                 f"cell_counts.{pct_key}={rep_pct} != recomputed {calc_pct:.4f}")

    gmin = s.get("global_min")
    _require(_is_finite_num(gmin) and float(gmin) < 0.0, "global_min must be finite and < 0")
    gmin_loc = s.get("global_min_loc")
    _require(isinstance(gmin_loc, list) and len(gmin_loc) == 3 and _is_finite_num(gmin_loc[2]),
             "invalid global_min_loc")
    _require(abs(float(gmin_loc[2]) - float(gmin)) <= 1e-12, "global_min_loc[2] != global_min")
    if cc["le_minus1_log2_NaN_crash"] == 0 and cc["lt_minus1"] == 0:
        _require(float(gmin) > -1.0, f"global_min {gmin} <= -1.0 conflicts with zero le_minus1 count")
    else:
        _require(float(gmin) <= -1.0, f"global_min {gmin} > -1.0 conflicts with non-zero le_minus1 count")

    n_aff_cancers = s.get("n_affected_cancers")
    n_aff_samples = s.get("n_affected_samples_exact_intersection")
    _require(type(n_aff_cancers) is int and 1 <= n_aff_cancers <= 100, "invalid n_affected_cancers")
    _require(type(n_aff_samples) is int and 1 <= n_aff_samples <= n_samples,
             "invalid n_affected_samples_exact_intersection")
    chr_y_na = s.get("chrY_6_genes_na_each")
    if chr_y_na is not None:
        _require(type(chr_y_na) is int and 0 <= chr_y_na <= n_samples, "invalid chrY_6_genes_na_each")

    zombies = list(s.get("live_gdc_redacted_zombies_in_ebpp") or [])
    _require(len(zombies) >= 1 and len(set(zombies)) == len(zombies), "live_gdc_redacted_zombies_in_ebpp invalid")
    for z in zombies:
        _require(isinstance(z, str) and bool(_TCGA_ALIQUOT_RE.fullmatch(z)), f"invalid redacted barcode: {z!r}")

    markers = s.get("gn_a261_skcm_uterine_markers_rsem")
    uterine_ratio = None
    if isinstance(markers, dict):
        _require("TCGA-GN-A261-06A-12R-A18S-07" in zombies, "TCGA-GN-A261-06A-12R-A18S-07 missing from redacted list")
        for g in ("MYH11", "ACTA2", "ESR1", "PGR"):
            _require(_is_finite_num(markers.get(g)) and float(markers[g]) >= 1000.0, f"uterine marker {g} not >= 1000")
        for g in ("MLANA", "MAGEA1"):
            _require(_is_finite_num(markers.get(g)) and 0.0 <= float(markers[g]) <= 20.0, f"melanoma marker {g} not <= 20")
        uterine_ratio = _ratio_or_inf(float(markers["MYH11"]), float(markers["MLANA"]))
        _require(uterine_ratio >= 1000.0, f"MYH11/MLANA ratio {uterine_ratio:.1f} below 1000x")

    table_rows: list[list[Any]] = [
        ["Matrix dimensions", f"{n_genes:,} x {n_samples:,}", f"{total_cells:,} cells", f"MD5 {file_md5[:12]}..."],
        ["NA entries", f"{cc['NA']:,}", f"{100.0 * cc['NA'] / total_cells:.4f}%", f"{n_aff_samples:,} samples ({n_aff_cancers} cancers)"],
        ["Negative entries (< 0)", f"{cc['negative_lt_0']:,}", f"{100.0 * cc['negative_lt_0'] / total_cells:.4f}%", f"min {float(gmin):.6f}"],
        ["Entries <= -1.0", f"{cc['le_minus1_log2_NaN_crash']:,}", f"{100.0 * cc['le_minus1_log2_NaN_crash'] / total_cells:.4f}%", "log2(x+1) avoids NaN"],
        ["Live GDC-redacted barcodes", f"{len(zombies)}", "Present in EB++", ", ".join(z.split('-')[2] for z in zombies[:4]) + "..."],
    ]
    if isinstance(markers, dict) and uterine_ratio is not None:
        table_rows.append([
            "TCGA-GN-A261-06A lineage",
            f"MYH11 {float(markers['MYH11']):,.0f}",
            f"MLANA {float(markers['MLANA']):,.2f}",
            f"{uterine_ratio:,.0f}x myometrial/melanoma",
        ])

    metrics: dict[str, Any] = {
        "file_md5": file_md5,
        "n_genes": n_genes,
        "n_samples": n_samples,
        "total_cells": total_cells,
        "na_count": cc["NA"],
        "pct_na": round(100.0 * cc["NA"] / total_cells, 4),
        "negative_count": cc["negative_lt_0"],
        "pct_negative": round(100.0 * cc["negative_lt_0"] / total_cells, 4),
        "le_minus1_count": cc["le_minus1_log2_NaN_crash"],
        "global_min": float(gmin),
        "n_affected_cancers": n_aff_cancers,
        "n_affected_samples": n_aff_samples,
        "chrY_6_genes_na_each": chr_y_na,
        "redacted_barcode_count": len(zombies),
        "gn_a261_myh11_over_mlana": None if uterine_ratio is None else round(uterine_ratio, 1),
    }
    evidence_table = {
        "caption": (
            f"Verified EB++ scan totals ({n_genes:,} x {n_samples:,}; {cc['NA']:,} NA, {cc['negative_lt_0']:,} negative, "
            f"global min {float(gmin):.6f}) and {len(zombies)} live GDC-redacted entity barcodes."
        ),
        "headers": ["Metric", "Value", "Proportion / Counterpart", "Verification Note"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 12: mirror-cohort-truncation-v1
# ---------------------------------------------------------------------------
_VENN4_MIRRORS = ("GDC", "EBPP", "RC3", "TOIL")
_VENN4_EXPECTED_KEYS = frozenset({
    "GDC", "EBPP", "RC3", "TOIL",
    "GDC&EBPP", "GDC&RC3", "GDC&TOIL", "EBPP&RC3", "EBPP&TOIL", "RC3&TOIL",
    "GDC&EBPP&RC3", "GDC&EBPP&TOIL", "GDC&RC3&TOIL", "EBPP&RC3&TOIL",
    "GDC&EBPP&RC3&TOIL",
})


def _verify_mirror_cohort_truncation_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    _require(isinstance(s, dict), "slice must be an object")
    _check_slice_profile_tag(s, "mirror-cohort-truncation-v1")

    mirror_label = str(s.get("mirror") or "").strip()
    _require(bool(mirror_label), "missing mirror description")

    venn = s.get("venn_4way_sample15")
    _require(isinstance(venn, dict) and set(venn.keys()) == _VENN4_EXPECTED_KEYS,
             "venn_4way_sample15 must contain all 15 non-empty subsets of GDC/EBPP/RC3/TOIL")
    for vk, vv in venn.items():
        _require(type(vv) is int and vv >= 0, f"venn_4way_sample15[{vk}] must be non-negative int")
    missing_from_toil = venn["GDC&EBPP&RC3"]
    shared_all4 = venn["GDC&EBPP&RC3&TOIL"]
    _require(shared_all4 > 0 and missing_from_toil > 0, "expected positive 4-way overlap and TOIL-missing count")
    if "venn_shared_in_gdc_ebpp_rc3_missing_from_toil" in s:
        _require(
            s["venn_shared_in_gdc_ebpp_rc3_missing_from_toil"] == missing_from_toil,
            "venn_shared_in_gdc_ebpp_rc3_missing_from_toil disagrees with Venn cell GDC&EBPP&RC3",
        )
    venn_union = sum(venn.values())

    ga_excl = s.get("ga_exclusions")
    _require(isinstance(ga_excl, dict) and len(ga_excl) >= 1, "ga_exclusions cannot be empty")
    min_drop_pct = float(s.get("min_cohort_loss_pct", 25.0))
    _require(math.isfinite(min_drop_pct) and min_drop_pct >= 25.0, "min_cohort_loss_pct must be >= 25.0")

    truncated_cohorts: list[str] = []
    cohort_metrics: dict[str, dict[str, Any]] = {}
    min_ga_retention_pct = 100.0
    table_rows: list[list[Any]] = [
        ["4-way Venn (GDC & EB++ & RC3 & TOIL)", f"{shared_all4:,}", f"{venn_union:,} union", "Core shared samples"],
        ["GDC & EB++ & RC3 only (absent in TOIL)", f"{missing_from_toil:,}", f"{100.0 * missing_from_toil / venn_union:.2f}%", "Missing from TOIL"],
    ]

    for cohort in sorted(ga_excl):
        if cohort == "LAML_inconsistency":
            continue
        cd = ga_excl[cohort]
        _require(isinstance(cd, dict), f"{cohort}: invalid record")
        gdc_n = cd.get("gdc_n")
        toil_n = cd.get("toil_n")
        ga_drop = cd.get("ga_dropped")
        ga_tot = cd.get("ga_total")
        rep_loss = cd.get("cohort_loss_pct")
        _require(all(type(x) is int for x in (gdc_n, toil_n, ga_drop, ga_tot)), f"{cohort}: counts must be ints")
        _require(_is_finite_num(rep_loss), f"{cohort}: invalid cohort_loss_pct")
        _require(0 <= toil_n <= gdc_n and gdc_n > 0, f"{cohort}: invalid gdc_n/toil_n")
        _require(0 <= ga_drop <= ga_tot <= gdc_n, f"{cohort}: invalid ga_dropped/ga_total")

        net_drop = gdc_n - toil_n
        _require(ga_drop <= net_drop, f"{cohort}: ga_dropped ({ga_drop}) exceeds net drop ({net_drop})")
        calc_loss_pct = 100.0 * net_drop / gdc_n
        _require(abs(calc_loss_pct - float(rep_loss)) <= 0.05,
                 f"{cohort}: cohort_loss_pct={rep_loss} != recomputed {calc_loss_pct:.2f}")
        ga_share = _ratio_or_inf(float(ga_drop), float(net_drop)) if net_drop > 0 else 0.0
        ga_ret_pct = 100.0 * (ga_tot - ga_drop) / ga_tot if ga_tot > 0 else 100.0
        min_ga_retention_pct = min(min_ga_retention_pct, ga_ret_pct)

        if calc_loss_pct >= min_drop_pct and ga_share >= 0.80:
            truncated_cohorts.append(cohort)

        cohort_metrics[cohort] = {
            "gdc_n": gdc_n,
            "toil_n": toil_n,
            "cohort_loss_pct": round(calc_loss_pct, 2),
            "ga_dropped": ga_drop,
            "ga_total": ga_tot,
            "ga_share_of_net_drop_pct": round(100.0 * ga_share, 2),
        }
        table_rows.append([
            f"TCGA-{cohort}",
            f"{toil_n} / {gdc_n}",
            f"-{calc_loss_pct:.2f}%",
            f"{ga_drop}/{ga_tot} GA dropped ({100.0 * ga_share:.1f}% of drop)",
        ])

    _require(len(truncated_cohorts) >= 1,
             f"no cohort shows >= {min_drop_pct}% truncation dominated (>= 80%) by Illumina GA exclusion")

    laml_inc = ga_excl.get("LAML_inconsistency")
    laml_ga_ret_pct = None
    if isinstance(laml_inc, dict):
        lk = laml_inc.get("ga_kept")
        lt = laml_inc.get("ga_total")
        _require(type(lk) is int and type(lt) is int and 0 <= lk <= lt and lt > 0, "invalid LAML_inconsistency")
        laml_ga_ret_pct = 100.0 * lk / lt
        _require(laml_ga_ret_pct > min_ga_retention_pct + 50.0,
                 "LAML GA retention does not sharply exceed truncated cohort GA retention")
        table_rows.append([
            "TCGA-LAML (contrast)",
            f"{lk}/{lt} GA kept",
            f"{laml_ga_ret_pct:.1f}% kept",
            f"{laml_inc.get('ga_iix_kept', 0)} GA IIx retained",
        ])

    metrics: dict[str, Any] = {
        "mirror": mirror_label,
        "venn_union_sample15": venn_union,
        "venn_shared_all4": shared_all4,
        "venn_shared_gdc_ebpp_rc3_missing_toil": missing_from_toil,
        "truncated_cohorts_ge_25pct": truncated_cohorts,
        "cohorts": cohort_metrics,
        "laml_ga_retention_pct": None if laml_ga_ret_pct is None else round(laml_ga_ret_pct, 2),
    }
    evidence_table = {
        "caption": (
            f"4-way sample_15 Venn check ({missing_from_toil:,} shared in GDC/EB++/recount3 missing from TOIL) "
            f"and Illumina GA cohort truncation ({', '.join(truncated_cohorts)} >= {min_drop_pct:g}% loss)."
        ),
        "headers": ["Cohort / Venn Set", "Retained / Total", "Loss / Share", "Platform Attribution"],
        "rows": table_rows,
    }
    return metrics, evidence_table


# ---------------------------------------------------------------------------
# Profile 7: portal-cellline-mixing-v1
# ---------------------------------------------------------------------------
_CELLLINE_SAMPLE_ID_RE = re.compile(
    r"^(GTEX-[A-Z0-9]+-[A-Z0-9]+-(?:[0-9]+-)?SM-[A-Z0-9]+(?:\.[0-9]+)?|TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}-[0-9]{2}[A-Z]?|SRR[0-9]+)$"
)
_FREEZE_IN_TOKENS = {"RNASEQ", "USE ME"}
_FREEZE_OUT_TOKENS = {"EXCLUDE", ""}
_ALL_ZERO_SHA256 = "0" * 64


def _normalize_gtex_id(sid: str) -> str:
    return sid[:-2] if sid.endswith(".1") else sid


def _is_int_strict(v: Any) -> bool:
    return type(v) is int


def _verify_portal_cellline_mixing_v1(
    entry: dict[str, Any], s: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify cell-line mixing into primary-tissue buckets across portals, recomputes, and model tracks.

    Independently recounts every embedded cell-line record (and primary-tissue record whenever
    embedded or referenced via id_pools), validates accession regexes and disjointness,
    recomputes SHA-256 digests of sorted ID lists inside the sandbox, checks cross-bucket
    subsets, and ties required evidence sections to the entry's SHA-256-pinned sources.
    """
    _require(isinstance(s, dict), "slice must be an object")
    _require(s.get("profile") == "portal-cellline-mixing-v1", "slice.profile mismatch")
    _require(
        _sha256_bytes(_canonical_json_bytes(entry.get("sources") or [])) == s.get("sources_sha256"),
        "capture manifest mismatch",
    )

    source_names = {str(src.get("name") or "") for src in (entry.get("sources") or []) if isinstance(src, dict)}

    # Optional deduplicated ID pools (used when multiple buckets share identical GTEx sample sets)
    id_pools_raw = s.get("id_pools") or {}
    _require(isinstance(id_pools_raw, dict), "id_pools must be an object")
    id_pools: dict[str, list[str]] = {}
    for pname, plist in id_pools_raw.items():
        _require(isinstance(pname, str) and bool(pname.strip()), "invalid id_pools key")
        _require(isinstance(plist, list) and len(plist) >= 1, f"id_pools[{pname!r}] must be non-empty list")
        seen_p: set[str] = set()
        clean_p: list[str] = []
        for item in plist:
            _require(isinstance(item, str) and bool(_CELLLINE_SAMPLE_ID_RE.fullmatch(item)),
                     f"id_pools[{pname!r}]: invalid sample ID {item!r}")
            _require(item not in seen_p, f"id_pools[{pname!r}]: duplicate sample ID {item!r}")
            seen_p.add(item)
            clean_p.append(item)
        id_pools[pname] = clean_p

    buckets = list(s.get("buckets") or [])
    _require(len(buckets) >= 1, "portal-cellline-mixing-v1 requires >= 1 audited bucket")

    bucket_metrics: list[dict[str, Any]] = []
    table_rows: list[list[Any]] = []
    total_cell_lines = 0
    total_records_sum = 0
    seen_buckets: set[tuple[str, str]] = set()
    bucket_cell_ids_exact: dict[tuple[str, str], set[str]] = {}
    bucket_cell_ids_norm: dict[tuple[str, str], set[str]] = {}
    bucket_cell_labels: dict[tuple[str, str], str] = {}
    all_cell_ids_exact_to_label: dict[str, set[str]] = {}

    for b in buckets:
        _require(isinstance(b, dict), "bucket must be an object")
        src_name = str(b.get("source_name") or "").strip()
        portal_lbl = str(b.get("portal_label") or "").strip()
        cell_lbl = str(b.get("cell_line_label") or "").strip()
        _require(bool(src_name) and bool(portal_lbl) and bool(cell_lbl), "bucket missing source/label fields")
        bkey = (src_name, portal_lbl)
        _require(bkey not in seen_buckets, f"duplicate bucket {bkey!r}")
        seen_buckets.add(bkey)

        n_tot = b.get("total_records")
        n_prim = b.get("primary_tissue_records")
        n_cell = b.get("cell_line_records")
        _require(
            _is_int_strict(n_tot) and _is_int_strict(n_prim) and _is_int_strict(n_cell)
            and n_tot >= 2 and n_prim >= 0 and n_cell >= 1
            and n_prim + n_cell == n_tot,
            f"{src_name} ({portal_lbl}): invalid record counts ({n_prim} + {n_cell} != {n_tot})",
        )

        # Independently recount every cell-line record from verbatim embedded cell_line_rows or cell_line_id_pool
        cl_rows_raw = b.get("cell_line_rows")
        cl_pool_ref = b.get("cell_line_id_pool")
        _require(
            (cl_rows_raw is not None) ^ (cl_pool_ref is not None),
            f"{src_name} ({portal_lbl}): must provide exactly one of cell_line_rows or cell_line_id_pool",
        )
        cl_id_to_freeze: dict[str, str] = {}
        cl_ids_list: list[str] = []
        cl_sampids_norm: set[str] = set()
        if cl_rows_raw is not None:
            _require(isinstance(cl_rows_raw, list) and len(cl_rows_raw) >= 1,
                     f"{src_name} ({portal_lbl}): cell_line_rows must be a non-empty list")
            for row in cl_rows_raw:
                _require(isinstance(row, list) and len(row) == 2,
                         f"{src_name} ({portal_lbl}): each cell_line_rows entry must be [id, freeze]")
                rid, rfrz = row[0], row[1]
                _require(isinstance(rid, str) and bool(_CELLLINE_SAMPLE_ID_RE.fullmatch(rid)),
                         f"{src_name} ({portal_lbl}): invalid cell-line ID {rid!r}")
                _require(isinstance(rfrz, str), f"{src_name} ({portal_lbl}): freeze must be string")
                _require(rid not in cl_id_to_freeze, f"{src_name} ({portal_lbl}): duplicate cell-line ID {rid!r}")
                cl_id_to_freeze[rid] = rfrz
                cl_ids_list.append(rid)
                cl_sampids_norm.add(_normalize_gtex_id(rid))
        else:
            _require(isinstance(cl_pool_ref, str) and cl_pool_ref in id_pools,
                     f"{src_name} ({portal_lbl}): unknown cell_line_id_pool {cl_pool_ref!r}")
            pool_frz = str(b.get("cell_line_pool_freeze") or "Cell Line")
            for rid in id_pools[cl_pool_ref]:
                cl_id_to_freeze[rid] = pool_frz
                cl_ids_list.append(rid)
                cl_sampids_norm.add(_normalize_gtex_id(rid))

        # Recount verification: declared count MUST equal len(embedded cell-line records)
        _require(len(cl_ids_list) == n_cell,
                 f"{src_name} ({portal_lbl}): recounted {len(cl_ids_list)} cell-line IDs != declared {n_cell}")

        # Recompute SHA-256 of sorted cell-line IDs directly inside sandbox
        recomputed_c_sha = _sha256_bytes(("\n".join(sorted(cl_ids_list)) + "\n").encode("utf-8"))
        c_sha = str(b.get("cell_line_ids_sha256") or "")
        _require(c_sha == recomputed_c_sha and c_sha != _ALL_ZERO_SHA256,
                 f"{src_name} ({portal_lbl}): cell_line_ids_sha256 mismatch (expected {recomputed_c_sha})")

        # Primary-tissue IDs: independently recount whenever embedded inline or via primary_id_pool
        prim_ids_raw = b.get("primary_ids")
        prim_pool_ref = b.get("primary_id_pool")
        prim_extra_raw = b.get("primary_extra_ids") or []
        _require(isinstance(prim_extra_raw, list), f"{src_name}: primary_extra_ids must be list")
        prim_ids_verified: list[str] | None = None
        if prim_ids_raw is not None:
            _require(prim_pool_ref is None, f"{src_name}: cannot set both primary_ids and primary_id_pool")
            _require(isinstance(prim_ids_raw, list), f"{src_name}: primary_ids must be list")
            seen_pr: set[str] = set()
            for pid in prim_ids_raw:
                _require(isinstance(pid, str) and bool(_CELLLINE_SAMPLE_ID_RE.fullmatch(pid)),
                         f"{src_name}: invalid primary ID {pid!r}")
                _require(pid not in seen_pr, f"{src_name}: duplicate primary ID {pid!r}")
                seen_pr.add(pid)
            prim_ids_verified = list(prim_ids_raw)
        elif prim_pool_ref is not None:
            _require(isinstance(prim_pool_ref, str) and prim_pool_ref in id_pools,
                     f"{src_name}: unknown primary_id_pool {prim_pool_ref!r}")
            prim_ids_verified = list(id_pools[prim_pool_ref])
            for pid in prim_extra_raw:
                _require(isinstance(pid, str) and bool(_CELLLINE_SAMPLE_ID_RE.fullmatch(pid)),
                         f"{src_name}: invalid primary_extra_ids entry {pid!r}")
                _require(pid not in prim_ids_verified, f"{src_name}: duplicate primary ID {pid!r}")
                prim_ids_verified.append(pid)

        p_sha = b.get("primary_ids_sha256")
        if n_prim == 0:
            _require(prim_ids_verified is None or len(prim_ids_verified) == 0,
                     f"{src_name}: primary_ids provided for zero-primary bucket")
        elif prim_ids_verified is not None:
            _require(len(prim_ids_verified) == n_prim,
                     f"{src_name} ({portal_lbl}): recounted {len(prim_ids_verified)} primary IDs != declared {n_prim}")
            _require(set(prim_ids_verified).isdisjoint(set(cl_ids_list)),
                     f"{src_name} ({portal_lbl}): primary_ids overlap cell_line_rows")
            recomputed_p_sha = _sha256_bytes(("\n".join(sorted(prim_ids_verified)) + "\n").encode("utf-8"))
            _require(str(p_sha or "") == recomputed_p_sha and recomputed_p_sha != _ALL_ZERO_SHA256,
                     f"{src_name} ({portal_lbl}): primary_ids_sha256 mismatch (expected {recomputed_p_sha})")
        else:
            # Slice-size fallback (only permitted when full primary pool exceeds 64 KiB cap):
            # require non-trivial hash distinct from cell_line_ids_sha256 AND verified disjoint primary examples.
            _require(
                isinstance(p_sha, str) and bool(re.fullmatch(r"[0-9a-f]{64}", p_sha))
                and p_sha != _ALL_ZERO_SHA256 and p_sha != c_sha and len(set(p_sha)) >= 8,
                f"{src_name} ({portal_lbl}): invalid or degenerate primary_ids_sha256",
            )
            p_ex = list(b.get("verified_primary_examples") or [])
            _require(len(p_ex) >= 3 and len(p_ex) <= n_prim,
                     f"{src_name} ({portal_lbl}): requires 3..{n_prim} verified_primary_examples when primary_ids omitted")
            seen_pe: set[str] = set()
            for pid in p_ex:
                _require(isinstance(pid, str) and bool(_CELLLINE_SAMPLE_ID_RE.fullmatch(pid)),
                         f"{src_name} ({portal_lbl}): invalid primary example ID {pid!r}")
                _require(pid not in seen_pe and pid not in cl_id_to_freeze,
                         f"{src_name} ({portal_lbl}): duplicate or cell-line-colliding primary example {pid!r}")
                seen_pe.add(pid)

        # Verify examples are a strict subset of embedded cell_line_rows
        examples = list(b.get("verified_cell_line_examples") or [])
        min_ex = min(3, n_cell)
        _require(min_ex <= len(examples) <= n_cell,
                 f"{src_name} ({portal_lbl}): verified_cell_line_examples count {len(examples)} out of bounds [{min_ex}, {n_cell}]")
        seen_ex: set[str] = set()
        for ex in examples:
            _require(isinstance(ex, dict), "example must be an object")
            ex_id = str(ex.get("id") or "").strip()
            ex_smtsd = str(ex.get("smtsd") or "").strip()
            ex_frz = ex.get("freeze")
            _require(bool(ex_id) and ex_id not in seen_ex, f"{src_name}: invalid/duplicate example id {ex_id!r}")
            _require(ex_id in cl_id_to_freeze, f"{src_name}: example {ex_id!r} absent from verified cell_line_rows")
            _require(ex_smtsd.lower() == cell_lbl.lower(), f"{src_name}: example {ex_id} smtsd {ex_smtsd!r} != {cell_lbl!r}")
            if ex_frz is not None:
                _require(str(ex_frz) == cl_id_to_freeze[ex_id],
                         f"{src_name}: example {ex_id} freeze {ex_frz!r} != embedded {cl_id_to_freeze[ex_id]!r}")
            seen_ex.add(ex_id)

        # Strict integer & recounted freeze_breakdown verification
        frz_info = b.get("freeze_breakdown")
        frz_note = ""
        if frz_info is not None:
            _require(isinstance(frz_info, dict), f"{src_name}: freeze_breakdown must be an object")
            c_in = frz_info.get("cell_line_in_freeze")
            c_ex = frz_info.get("cell_line_excluded")
            p_in = frz_info.get("primary_in_freeze")
            p_ex = frz_info.get("primary_excluded")
            _require(
                all(_is_int_strict(v) and v >= 0 for v in (c_in, c_ex, p_in, p_ex)),
                f"{src_name}: freeze_breakdown counts must be non-negative integers",
            )
            _require(c_in + c_ex == n_cell, f"{src_name}: cell_line freeze sum {c_in + c_ex} != {n_cell}")
            _require(p_in + p_ex == n_prim, f"{src_name}: primary freeze sum {p_in + p_ex} != {n_prim}")
            # Independently recount cell-line freeze membership from embedded cell_line_rows
            rec_in = sum(1 for f in cl_id_to_freeze.values() if f in _FREEZE_IN_TOKENS)
            rec_ex = sum(1 for f in cl_id_to_freeze.values() if f in _FREEZE_OUT_TOKENS)
            _require(rec_in + rec_ex == n_cell,
                     f"{src_name}: unrecognized freeze token(s) in cell_line_rows")
            _require(rec_in == c_in and rec_ex == c_ex,
                     f"{src_name}: recounted cell-line freeze ({rec_in}/{rec_ex}) != declared ({c_in}/{c_ex})")
            frz_tot = c_in + p_in
            frz_pct = round(100.0 * c_in / frz_tot, 2) if frz_tot > 0 else 0.0
            frz_note = f"; in freeze: {c_in}/{frz_tot} ({frz_pct:.1f}%)"

        pct = round(100.0 * n_cell / n_tot, 2)
        total_cell_lines += n_cell
        total_records_sum += n_tot
        bucket_cell_ids_exact[bkey] = set(cl_ids_list)
        bucket_cell_ids_norm[bkey] = cl_sampids_norm
        bucket_cell_labels[bkey] = cell_lbl
        for rid in cl_ids_list:
            all_cell_ids_exact_to_label.setdefault(rid, set()).add(cell_lbl.lower())

        bm: dict[str, Any] = {
            "source_name": src_name,
            "portal_label": portal_lbl,
            "cell_line_label": cell_lbl,
            "total_records": n_tot,
            "primary_tissue_records": n_prim,
            "cell_line_records": n_cell,
            "cell_line_pct": pct,
            "cell_line_ids_sha256": recomputed_c_sha,
            "primary_ids_recounted": prim_ids_verified is not None or n_prim == 0,
            "verified_example_count": len(examples),
        }
        if frz_info is not None:
            bm["freeze_breakdown"] = {
                "cell_line_in_freeze": c_in,
                "cell_line_excluded": c_ex,
                "primary_in_freeze": p_in,
                "primary_excluded": p_ex,
            }
        bucket_metrics.append(bm)
        table_rows.append([
            f"{src_name} ({portal_lbl})",
            f"{n_tot:,} total ({n_prim:,} primary)",
            f"{n_cell:,} / {n_tot:,} ({pct:.1f}%){frz_note}",
            cell_lbl,
        ])

    # Cross-bucket relational checks (e.g., recount2 cell-line SAMPIDs subset of recount3; XenaShiny == Xena TOIL)
    for chk in list(s.get("cross_bucket_checks") or []):
        _require(isinstance(chk, dict), "cross_bucket_checks entry must be object")
        rel = str(chk.get("relation") or "")
        sub_k = (str(chk.get("subset_source") or ""), str(chk.get("subset_portal_label") or ""))
        sup_k = (str(chk.get("superset_source") or ""), str(chk.get("superset_portal_label") or ""))
        _require(sub_k in bucket_cell_ids_norm and sup_k in bucket_cell_ids_norm,
                 f"cross_bucket_checks references unknown bucket {sub_k!r} / {sup_k!r}")
        if rel == "cell_line_subset_normalized":
            _require(bucket_cell_ids_norm[sub_k] <= bucket_cell_ids_norm[sup_k],
                     f"cross_bucket_checks failed: {sub_k} not subset of {sup_k}")
        elif rel == "cell_line_equal_exact":
            _require(bucket_cell_ids_exact[sub_k] == bucket_cell_ids_exact[sup_k],
                     f"cross_bucket_checks failed: {sub_k} != {sup_k}")
        else:
            _require(False, f"unsupported cross_bucket_checks relation {rel!r}")

    # Source-manifest enforcement: prevent stripping model_tracks / marker_checks / wrapper_lines
    requires_models = bool(source_names & {"targets_gtex.txt", "functional_tracks_metadata.csv"})
    requires_markers = bool(source_names & {"E-GTEX-8-tpms.tsv", "TcgaTargetGtex_rsem_gene_tpm.gz"})
    requires_wrapper = "query.R" in source_names
    requires_full_primary = bool(source_names & {"E-GTEX-8-configuration.xml", "tcga_gtex.rda"})
    if requires_full_primary:
        _require(all(bm["primary_ids_recounted"] for bm in bucket_metrics),
                 "full primary_ids recount is mandatory for portal/atlas slices")

    model_tracks_raw = list(s.get("model_tracks") or [])
    if requires_models:
        _require(len(model_tracks_raw) >= 2, "model_tracks required when Borzoi/NTv3 track sources are pinned")
    model_metrics: list[dict[str, Any]] = []
    for mt in model_tracks_raw:
        _require(isinstance(mt, dict), "model_tracks item must be an object")
        mname = str(mt.get("model") or "").strip()
        tid = str(mt.get("track_id") or "").strip()
        albl = str(mt.get("assigned_label") or "").strip()
        clbl = str(mt.get("true_smtsd") or "").strip()
        ntrk = mt.get("total_tracks_in_bucket")
        ncell_trk = mt.get("cell_line_tracks_in_bucket")
        _require(bool(mname) and bool(tid) and bool(albl) and bool(clbl), "model_tracks missing required fields")
        _require(_is_int_strict(ntrk) and _is_int_strict(ncell_trk) and ntrk >= 1 and 1 <= ncell_trk <= ntrk,
                 f"{mname}: invalid track fraction {ncell_trk}/{ntrk}")
        # Track ID MUST exist in the independently verified cell-line rows with matching SMTSD!
        _require(tid in all_cell_ids_exact_to_label,
                 f"{mname}: track_id {tid!r} absent from verified bucket cell_line_rows")
        _require(clbl.lower() in all_cell_ids_exact_to_label[tid],
                 f"{mname}: track_id {tid!r} true_smtsd {clbl!r} mismatches verified bucket label")
        mpct = round(100.0 * ncell_trk / ntrk, 2)
        model_metrics.append({
            "model": mname,
            "track_id": tid,
            "assigned_label": albl,
            "true_smtsd": clbl,
            "cell_line_tracks_in_bucket": ncell_trk,
            "total_tracks_in_bucket": ntrk,
            "cell_line_track_pct": mpct,
        })
        table_rows.append([
            f"{mname} ({albl})",
            f"{ntrk} tracks in bucket",
            f"{ncell_trk} / {ntrk} ({mpct:.1f}%): {tid}",
            clbl,
        ])

    marker_checks_raw = list(s.get("marker_checks") or [])
    if requires_markers:
        _require(len(marker_checks_raw) >= 4, "marker_checks (>= 4) required when expression matrix sources are pinned")
    marker_metrics: list[dict[str, Any]] = []
    for mk in marker_checks_raw:
        _require(isinstance(mk, dict), "marker_checks item must be an object")
        gene = str(mk.get("gene") or "").strip()
        unit = str(mk.get("unit") or "TPM").strip()
        va = float(mk["cell_line_or_mixed_value"])
        vb = float(mk["primary_tissue_value"])
        obs_lfc = float(mk["log2_ratio_plus1"])
        _require(bool(gene) and math.isfinite(va) and math.isfinite(vb) and va >= 0.0 and vb >= 0.0, f"invalid marker {gene!r}")
        exp_lfc = math.log2((va + 1.0) / (vb + 1.0))
        _require(abs(exp_lfc - obs_lfc) <= 0.01, f"marker {gene}: log2_ratio_plus1 {obs_lfc} != {exp_lfc:.4f}")
        marker_metrics.append({
            "gene": gene,
            "unit": unit,
            "cell_line_or_mixed_value": va,
            "primary_tissue_value": vb,
            "log2_ratio_plus1": round(exp_lfc, 4),
        })
        table_rows.append([
            f"Marker {gene} ({unit})",
            f"Primary: {vb:,.2f}",
            f"Mixed/Cell-line: {va:,.2f} (log2((TPM+1)) ratio {exp_lfc:+.2f})",
            str(mk.get("context") or "Verified expression divergence"),
        ])

    wrapper_lines = list(s.get("wrapper_lines") or [])
    if requires_wrapper:
        _require(len(wrapper_lines) >= 3 and any("tissuesGTEx" in x for x in wrapper_lines),
                 "wrapper_lines citing tissuesGTEx required when query.R is pinned")
    if wrapper_lines:
        _require(all(isinstance(x, str) and bool(x.strip()) for x in wrapper_lines), "invalid wrapper_lines")

    metrics: dict[str, Any] = {
        "audited_bucket_count": len(bucket_metrics),
        "total_audited_records": total_records_sum,
        "total_cell_line_records": total_cell_lines,
        "buckets": bucket_metrics,
    }
    if model_metrics:
        metrics["model_tracks"] = model_metrics
    if marker_metrics:
        metrics["marker_checks"] = marker_metrics
    if wrapper_lines:
        metrics["wrapper_line_count"] = len(wrapper_lines)

    evidence_table = {
        "caption": str(
            s.get("table_caption")
            or f"Offline verification of {len(bucket_metrics)} primary-tissue buckets containing unquarantined cell-line records."
        ),
        "headers": ["Source & Bucket", "Total / Primary", "Cell-Line Share / Signal", "Underlying GTEx Cell Line"],
        "rows": table_rows[:30],
    }
    return metrics, evidence_table



PROFILES = {
    "gepia2-laml-comparator-v2": _verify_gepia2_laml_comparator_v2,
    "gtex-marrow-recount-v1": _verify_gtex_marrow_recount_v1,
    "portal-cellline-mixing-v1": _verify_portal_cellline_mixing_v1,
    "gepia2-laml-comparator-v1": _verify_gepia2_laml_comparator_v1,
    "sex-label-mismatch-v1": _verify_sex_label_mismatch_v1,
    "channel-label-inversion-v1": _verify_channel_label_inversion_v1,
    "excel-date-mangling-v1": _verify_excel_date_mangling_v1,
    "duplicate-sample-columns-v1": _verify_duplicate_sample_columns_v1,
    "double-log-normalization-v1": _verify_double_log_normalization_v1,
    "paired-tumour-normal-inversion-v1": _verify_paired_tumour_normal_inversion_v1,
    "cross-mirror-aliquot-divergence-v1": _verify_cross_mirror_aliquot_divergence_v1,
    "unredacted-duplicate-patient-v1": _verify_unredacted_duplicate_patient_v1,
    "batch-cross-contamination-v1": _verify_batch_cross_contamination_v1,
    "matrix-na-neg-and-redaction-leak-v1": _verify_matrix_na_neg_and_redaction_leak_v1,
    "mirror-cohort-truncation-v1": _verify_mirror_cohort_truncation_v1,
}


def _candidate_core_entry_serializations(core: dict[str, Any]) -> list[tuple[dict[str, Any], bytes]]:
    variants: list[dict[str, Any]] = [core]
    # build_v1_dataset_detail may materialize empty optional lists for absent keys; also check stripped variants.
    without_empty_opt = {
        k: v
        for k, v in core.items()
        if not (k in ("linked_papers", "references") and v == [])
    }
    if without_empty_opt != core:
        variants.append(without_empty_opt)
    for opt_key in ("linked_papers", "references"):
        if core.get(opt_key) == []:
            sub = {k: v for k, v in core.items() if k != opt_key}
            if sub not in variants:
                variants.append(sub)

    out: list[tuple[dict[str, Any], bytes]] = []
    seen_bytes: set[bytes] = set()
    for obj in variants:
        for raw in (
            (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
            (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8"),
            _canonical_json_bytes(obj),
            _canonical_json_bytes(obj) + b"\n",
        ):
            if raw not in seen_bytes:
                seen_bytes.add(raw)
                out.append((obj, raw))
    return out


def _unwrap_dataset_entry(
    raw_entry: dict[str, Any],
    entry_bytes: bytes,
    *,
    allow_api_wrapper: bool,
    slice_sha: str,
    verifier_sha: str,
) -> tuple[dict[str, Any], bytes, dict[str, Any] | None]:
    is_api_wrapped = any(k in raw_entry for k in _API_WRAPPER_HINT_KEYS)
    if not is_api_wrapped:
        _require(
            len(entry_bytes) <= MAX_ENTRY_BYTES,
            f"entry.json exceeds {MAX_ENTRY_BYTES} byte limit (>{MAX_ENTRY_BYTES} bytes)",
        )
        return raw_entry, entry_bytes, None

    _require(
        allow_api_wrapper,
        "API-wrapped dataset JSON is only accepted in --entry / --slice standalone mode, not inside repository entry_dir",
    )

    core = {k: v for k, v in raw_entry.items() if k in _DATASET_ENTRY_CORE_KEYS and v is not None}
    embedded_report = raw_entry.get("verification_report")
    if not isinstance(embedded_report, dict):
        embedded_report = None

    top_verifier_sha = raw_entry.get("verifier_sha256")
    if isinstance(top_verifier_sha, str) and top_verifier_sha.strip():
        _require(
            verifier_sha == top_verifier_sha.strip(),
            f"verifier_sha256 mismatch against API wrapper: expected {top_verifier_sha.strip()}, got {verifier_sha}",
        )

    effective_entry = core
    effective_entry_bytes = (
        json.dumps(core, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")

    if embedded_report is not None:
        emb_digests = embedded_report.get("input_digests")
        _require(isinstance(emb_digests, dict), "embedded verification_report missing input_digests")

        exp_entry_sha = emb_digests.get("entry_json_sha256")
        if isinstance(exp_entry_sha, str) and exp_entry_sha.strip():
            matched_pair: tuple[dict[str, Any], bytes] | None = None
            for cand_obj, cand_bytes in _candidate_core_entry_serializations(core):
                if _sha256_bytes(cand_bytes) == exp_entry_sha.strip():
                    matched_pair = (cand_obj, cand_bytes)
                    break
            _require(
                matched_pair is not None,
                f"API-wrapped entry does not match verification_report.input_digests.entry_json_sha256 ({exp_entry_sha.strip()})",
            )
            effective_entry, effective_entry_bytes = matched_pair

        exp_slice_sha = emb_digests.get("slice_json_sha256")
        if isinstance(exp_slice_sha, str) and exp_slice_sha.strip():
            _require(
                slice_sha == exp_slice_sha.strip(),
                f"slice_json_sha256 mismatch against embedded verification_report: expected {exp_slice_sha.strip()}, got {slice_sha}",
            )

        exp_verifier_sha = emb_digests.get("verifier_sha256")
        if isinstance(exp_verifier_sha, str) and exp_verifier_sha.strip():
            _require(
                verifier_sha == exp_verifier_sha.strip(),
                f"verifier_sha256 mismatch against embedded verification_report: expected {exp_verifier_sha.strip()}, got {verifier_sha}",
            )

        exp_sources_sha = emb_digests.get("sources_manifest_sha256")
        if isinstance(exp_sources_sha, str) and exp_sources_sha.strip():
            actual_sources_sha = _sha256_bytes(_canonical_json_bytes(effective_entry.get("sources") or []))
            _require(
                actual_sources_sha == exp_sources_sha.strip(),
                f"sources_manifest_sha256 mismatch against embedded verification_report: expected {exp_sources_sha.strip()}, got {actual_sources_sha}",
            )

        emb_integ = embedded_report.get("integrity")
        if isinstance(emb_integ, dict) and isinstance(emb_integ.get("report_sha256"), str) and emb_integ["report_sha256"].strip():
            emb_body = {k: v for k, v in embedded_report.items() if k != "integrity"}
            actual_rsha = _sha256_bytes(_canonical_json_bytes(emb_body))
            _require(
                actual_rsha == emb_integ["report_sha256"].strip(),
                f"embedded verification_report integrity.report_sha256 mismatch: expected {emb_integ['report_sha256'].strip()}, got {actual_rsha}",
            )

    _require(
        len(effective_entry_bytes) <= MAX_ENTRY_BYTES,
        f"Stripped core entry exceeds {MAX_ENTRY_BYTES} byte limit",
    )
    return effective_entry, effective_entry_bytes, embedded_report


def verify_dataset_files(
    entry_path: Path,
    slice_path: Path,
    *,
    execution_mode: str = "local_verified_offline",
    container_image: str = "offline-python",
    container_image_digest: str = "local",
    runner_identity: str = "erratadb-dataset-verifier",
    git_commit_sha: str = "",
    allow_api_wrapper: bool = False,
) -> dict[str, Any]:
    max_raw_entry = MAX_API_ENTRY_BYTES if allow_api_wrapper else MAX_ENTRY_BYTES
    entry_bytes = _read_bounded_file(entry_path, max_bytes=max_raw_entry)
    slice_bytes = _read_bounded_file(slice_path, max_bytes=MAX_SLICE_BYTES)

    raw_entry = _load_strict_json(entry_bytes)
    _require(isinstance(raw_entry, dict), "entry JSON must be a JSON object")

    slice_sha = _sha256_bytes(slice_bytes)
    verifier_sha = _sha256_bytes(Path(__file__).read_bytes())

    entry, effective_entry_bytes, embedded_report = _unwrap_dataset_entry(
        raw_entry,
        entry_bytes,
        allow_api_wrapper=allow_api_wrapper,
        slice_sha=slice_sha,
        verifier_sha=verifier_sha,
    )

    # Schema validation if jsonschema is installed (always true in CI and local venv;
    # inside minimal Docker sandbox image jsonschema may not be installed, so host/CI validates schema too)
    schema_path = REPO_ROOT / "schema" / "dataset-erratum.schema.json"
    if schema_path.is_file():
        try:
            import jsonschema
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
            schema_errs = [e.message for e in v.iter_errors(entry)]
            _require(not schema_errs, f"Schema validation failed: {schema_errs[0] if schema_errs else ''}")
        except ImportError:
            pass

    copy_lint_passed: bool | None
    if lint_dataset_entry_copy is not None:
        lint_errs = lint_dataset_entry_copy(entry)
        _require(not lint_errs, "Editorial copy lint failed: " + "; ".join(lint_errs))
        copy_lint_passed = True
    else:
        print(
            "NOTE: agents.dataset_copy_lint is unavailable in standalone mode; skipping editorial copy lint.",
            file=sys.stderr,
        )
        copy_lint_passed = None

    _require(slice_sha == entry.get("slice_sha256"), f"slice_sha256 mismatch: expected {entry.get('slice_sha256')}, got {slice_sha}")

    slice_obj = _load_strict_json(slice_bytes)
    profile = str(entry.get("profile") or "")
    _require(profile in PROFILES, f"Unsupported or unreviewed EDE verifier profile: {profile!r}")

    metrics, evidence_table = PROFILES[profile](entry, slice_obj)

    if embedded_report is not None:
        if "metrics" in embedded_report:
            _require(
                metrics == embedded_report["metrics"],
                "Recomputed deterministic metrics do not match embedded verification_report.metrics",
            )
        if "evidence_table" in embedded_report:
            _require(
                evidence_table == embedded_report["evidence_table"],
                "Recomputed evidence_table does not match embedded verification_report.evidence_table",
            )

    sources_manifest_sha = _sha256_bytes(_canonical_json_bytes(entry.get("sources") or []))

    upstream_st = str((entry.get("upstream_status") or {}).get("status") or "active")
    badge = "upstream_fixed" if upstream_st == "upstream_fixed" else "verified"

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "entry_id": str(entry["id"]),
        "profile": profile,
        "executed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "execution_mode": execution_mode,
        "network_disabled": True,
        "container_image": container_image,
        "container_image_digest": container_image_digest,
        "runner_identity": runner_identity,
        "reproduced": True,
        "badge": badge,
        "copy_lint_passed": copy_lint_passed,
        "input_digests": {
            "entry_json_sha256": _sha256_bytes(effective_entry_bytes),
            "slice_json_sha256": slice_sha,
            "verifier_sha256": verifier_sha,
            "sources_manifest_sha256": sources_manifest_sha,
        },
        "metrics": metrics,
        "evidence_table": evidence_table,
    }
    report_sha = _sha256_bytes(_canonical_json_bytes(receipt))
    integrity: dict[str, Any] = {
        "report_sha256": report_sha,
        "signature_status": "unsigned_local",
        "runner_identity": runner_identity,
    }
    if re.fullmatch(r"[0-9a-f]{7,40}", str(git_commit_sha or "").strip()):
        integrity["git_commit_sha"] = str(git_commit_sha).strip()
    receipt["integrity"] = integrity
    return receipt


def verify_dataset_entry_dir(
    entry_dir: Path,
    *,
    execution_mode: str = "local_verified_offline",
    container_image: str = "offline-python",
    container_image_digest: str = "local",
    runner_identity: str = "erratadb-dataset-verifier",
    git_commit_sha: str = "",
) -> dict[str, Any]:
    return verify_dataset_files(
        entry_dir / "entry.json",
        entry_dir / "slice.json",
        execution_mode=execution_mode,
        container_image=container_image,
        container_image_digest=container_image_digest,
        runner_identity=runner_identity,
        git_commit_sha=git_commit_sha,
        allow_api_wrapper=False,
    )


def run_in_hardened_docker(
    entry_dir: Path,
    *,
    image: str = DEFAULT_DOCKER_IMAGE,
    runner_identity: str = "erratadb-ci-docker",
    git_commit_sha: str = "",
) -> dict[str, Any]:
    _assert_no_symlink_components(entry_dir, stop_at=REPO_ROOT if REPO_ROOT in entry_dir.parents else None)
    entry_dir = entry_dir.resolve()
    entry_path = entry_dir / "entry.json"
    slice_path = entry_dir / "slice.json"
    _require(entry_path.is_file() and not entry_path.is_symlink(), f"Missing {entry_path}")
    _require(slice_path.is_file() and not slice_path.is_symlink(), f"Missing {slice_path}")

    # Validate entry.json against dataset-erratum.schema.json on host BEFORE spawning Docker (fail-closed)
    entry_schema_path = REPO_ROOT / "schema" / "dataset-erratum.schema.json"
    _require(entry_schema_path.is_file(), f"Missing entry schema: {entry_schema_path}")
    import jsonschema
    entry_obj = _load_strict_json(_read_bounded_file(entry_path, max_bytes=131072))
    entry_v = jsonschema.Draft202012Validator(
        json.loads(entry_schema_path.read_text(encoding="utf-8")),
        format_checker=jsonschema.FormatChecker(),
    )
    entry_errs = [e.message for e in entry_v.iter_errors(entry_obj)]
    _require(not entry_errs, f"entry.json failed schema validation before Docker: {entry_errs[0] if entry_errs else ''}")

    img_id_proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        text=True,
        check=True,
    )
    img_digest = img_id_proc.stdout.strip()

    cmd = [
        "docker", "run", "--rm", "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--pids-limit=32",
        "--memory=256m",
        "--cpus=1",
        "--mount", f"type=bind,src={Path(__file__).resolve()},dst=/proof/runner/verify_dataset.py,readonly",
        "--mount", f"type=bind,src={(REPO_ROOT / 'agents' / 'dataset_copy_lint.py').resolve()},dst=/proof/agents/dataset_copy_lint.py,readonly",
        "--mount", f"type=bind,src={entry_path},dst=/proof/entry/entry.json,readonly",
        "--mount", f"type=bind,src={slice_path},dst=/proof/entry/slice.json,readonly",
        image,
        "python3", "-IB", "/proof/runner/verify_dataset.py",
        "/proof/entry",
        "--execution-mode", "isolated_docker_no_net",
        "--container-image", image,
        "--container-image-digest", img_digest,
        "--runner-identity", runner_identity,
        "--git-commit-sha", git_commit_sha,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Hardened Docker EDE verification failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    receipt = json.loads(proc.stdout)
    # Re-validate full JSON schema on host side (where jsonschema is guaranteed installed)
    schema_path = REPO_ROOT / "schema" / "dataset-verification.schema.json"
    if schema_path.is_file():
        import jsonschema
        v = jsonschema.Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")), format_checker=jsonschema.FormatChecker())
        errs = [e.message for e in v.iter_errors(receipt)]
        _require(not errs, f"Generated receipt failed schema validation: {errs[0] if errs else ''}")
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify an ErrataDB Dataset Erratum (EDE) offline.")
    parser.add_argument("entry_dir", nargs="?", type=Path, help="Path to datasets/YYYY/EDE-YYYY-NNNN directory")
    parser.add_argument(
        "--entry",
        dest="entry_path",
        type=Path,
        default=None,
        help="Path to raw entry.json or downloaded API-wrapped /api/v1/datasets/EDE-YYYY-NNNN.json",
    )
    parser.add_argument(
        "--slice",
        dest="slice_path",
        type=Path,
        default=None,
        help="Path to slice.json or downloaded /datasets/EDE-YYYY-NNNN.slice.json",
    )
    parser.add_argument("--docker", action="store_true", help="Execute inside hardened --network=none Docker container")
    parser.add_argument("--image", default=DEFAULT_DOCKER_IMAGE, help="Docker image tag for --docker mode")
    parser.add_argument("--write", action="store_true", help="Write verification.json into entry_dir")
    parser.add_argument("--execution-mode", default="local_verified_offline")
    parser.add_argument("--container-image", default="offline-python")
    parser.add_argument("--container-image-digest", default="local")
    parser.add_argument("--runner-identity", default="erratadb-dataset-verifier")
    parser.add_argument("--git-commit-sha", default=os.environ.get("GITHUB_SHA", ""))
    args = parser.parse_args(argv)

    has_file_flags = args.entry_path is not None or args.slice_path is not None
    if has_file_flags:
        if args.entry_path is None or args.slice_path is None:
            parser.error("--entry and --slice must be provided together.")
        if args.entry_dir is not None:
            parser.error("Provide either positional entry_dir OR --entry/--slice, not both.")
        if args.docker:
            parser.error("--docker requires a positional entry_dir inside the repository.")
        if args.write:
            parser.error("--write requires a positional entry_dir.")
    elif args.entry_dir is None:
        parser.error("Provide either positional entry_dir or both --entry <path> and --slice <path>.")

    try:
        if has_file_flags:
            receipt = verify_dataset_files(
                args.entry_path,
                args.slice_path,
                execution_mode=args.execution_mode,
                container_image=args.container_image,
                container_image_digest=args.container_image_digest,
                runner_identity=args.runner_identity,
                git_commit_sha=args.git_commit_sha,
                allow_api_wrapper=True,
            )
        elif args.docker:
            receipt = run_in_hardened_docker(
                args.entry_dir,
                image=args.image,
                runner_identity=args.runner_identity,
                git_commit_sha=args.git_commit_sha,
            )
        else:
            receipt = verify_dataset_entry_dir(
                args.entry_dir,
                execution_mode=args.execution_mode,
                container_image=args.container_image,
                container_image_digest=args.container_image_digest,
                runner_identity=args.runner_identity,
                git_commit_sha=args.git_commit_sha,
            )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.write:
        _assert_no_symlink_components(args.entry_dir, stop_at=REPO_ROOT if REPO_ROOT in args.entry_dir.parents else None)
        out_path = args.entry_dir / "verification.json"
        if out_path.is_symlink():
            print(f"ERROR: refusing to write through symlink: {out_path}", file=sys.stderr)
            return 1
        fd, tmp_name = tempfile.mkstemp(dir=str(args.entry_dir), prefix=".verification.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(rendered)
            os.replace(tmp_name, out_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
