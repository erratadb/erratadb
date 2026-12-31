#!/usr/bin/env python3
"""Australian-law conservative editorial copy linter for ErrataDB Dataset Errata (EDE).

Enforces strictly factual, non-accusatory, reproducible framing across all EDE
display prose fields:
- Blocks allegations of intent, fraud, fabrication, misconduct, or incompetence.
- Blocks HTML/angle brackets, control characters, invisible Unicode format chars,
  and em-dashes (U+2014).
- Requires explicit scope boundaries (`limitation`) and practical analyst guidance
  (`recommended_action`).
- Blocks unverified private/local paths or non-HTTP(S) URLs.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Words/phrases implying dishonesty, personal misconduct, or intent rather than
# observable deposited-file / portal discrepancies.
FORBIDDEN_ACCUSATORY_RE = re.compile(
    r"\b("
    r"fraud(?:ulent|ster)?|"
    r"fabricat(?:e|ed|es|ing|ion)|"
    r"falsif(?:y|ied|ies|ying|ication)|"
    r"faked?|"
    r"forged?|forgery|"
    r"cheating|cheated|"
    r"misconduct|"
    r"malpractice|"
    r"dishonest(?:y|ly)?|"
    r"decepti(?:ve|on)|deceit(?:ful)?|"
    r"cover[\s-]?up|"
    r"deliberate(?:ly)?|"
    r"intentional(?:ly)?|"
    r"malicious(?:ly)?|"
    r"scam(?:med|mer)?|"
    r"hoax|"
    r"incompeten(?:t|ce|tly)|"
    r"negligen(?:t|ce|tly)|"
    r"manipulat(?:e|ed|es|ing|ion)|"
    r"p[\s-]?hack(?:ed|ing)?|"
    r"cherry[\s-]?pick(?:ed|ing)?|"
    r"liar|lied|lying"
    r")\b",
    re.IGNORECASE,
)

PRIVATE_PATH_RE = re.compile(
    r"(?:/home/|/Users/|/mnt/ioDrive|[A-Za-z]:[/\\]Users[/\\])",
    re.IGNORECASE,
)
HTML_TAG_RE = re.compile(r"[<>]")

PROFILE_TO_DEFECT_CLASS: dict[str, str] = {
    "gepia2-laml-comparator-v1": "portal_comparator_mapping",
    "gepia2-laml-comparator-v2": "portal_comparator_mapping",
    "gtex-marrow-recount-v1": "portal_comparator_mapping",
    "portal-cellline-mixing-v1": "portal_comparator_mapping",
    "sex-label-mismatch-v1": "sex_label_mismatch",
    "channel-label-inversion-v1": "channel_label_inversion",
    "excel-date-mangling-v1": "mechanical_file_defect",
    "duplicate-sample-columns-v1": "mechanical_file_defect",
    "double-log-normalization-v1": "mechanical_file_defect",
    "paired-tumour-normal-inversion-v1": "mechanical_file_defect",
    "cross-mirror-aliquot-divergence-v1": "mechanical_file_defect",
    "unredacted-duplicate-patient-v1": "mechanical_file_defect",
    "batch-cross-contamination-v1": "mechanical_file_defect",
    "matrix-na-neg-and-redaction-leak-v1": "mechanical_file_defect",
    "mirror-cohort-truncation-v1": "mechanical_file_defect",
}


def _check_invisible_or_control(text: str) -> str | None:
    for idx, ch in enumerate(text):
        code = ord(ch)
        if ch == "\u2014":
            return f"contains forbidden em-dash (U+2014) at index {idx}"
        if ch in ("\n", "\r", "\t"):
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Cn") or code < 0x20:
            return f"contains forbidden control/format character U+{code:04X} at index {idx}"
    return None


def _iter_prose_fields(entry: dict[str, Any]) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = []
    for key in ("title", "summary", "finding", "limitation", "recommended_action"):
        val = entry.get(key)
        if isinstance(val, str):
            fields.append((key, val))
    target = entry.get("target")
    if isinstance(target, dict):
        for k in ("component", "species"):
            if isinstance(target.get(k), str):
                fields.append((f"target.{k}", target[k]))
    sb = entry.get("submitted_by")
    if isinstance(sb, dict):
        for k in ("name", "handle"):
            if isinstance(sb.get(k), str):
                fields.append((f"submitted_by.{k}", sb[k]))
    for i, ref in enumerate(entry.get("references") or []):
        if isinstance(ref, dict) and isinstance(ref.get("label"), str):
            fields.append((f"references[{i}].label", ref["label"]))
    hm = entry.get("headline_metric")
    if isinstance(hm, dict):
        for k in ("label", "expected", "observed", "unit"):
            if isinstance(hm.get(k), str):
                fields.append((f"headline_metric.{k}", hm[k]))
    us = entry.get("upstream_status")
    if isinstance(us, dict):
        if isinstance(us.get("notes"), str):
            fields.append(("upstream_status.notes", us["notes"]))
        for i, ror in enumerate(us.get("right_of_reply") or []):
            if isinstance(ror, dict) and isinstance(ror.get("summary"), str):
                fields.append((f"upstream_status.right_of_reply[{i}].summary", ror["summary"]))
    for i, lp in enumerate(entry.get("linked_papers") or []):
        if isinstance(lp, dict):
            for k in ("citation", "note"):
                if isinstance(lp.get(k), str):
                    fields.append((f"linked_papers[{i}].{k}", lp[k]))
    credit = entry.get("credit")
    if isinstance(credit, dict):
        if isinstance(credit.get("notes"), str):
            fields.append(("credit.notes", credit["notes"]))
        for i, d in enumerate(credit.get("discovered_by") or []):
            if isinstance(d, str):
                fields.append((f"credit.discovered_by[{i}]", d))
    return fields


def lint_dataset_entry_copy(entry: dict[str, Any]) -> list[str]:
    """Return a list of editorial / Australian-law safety violations (empty = PASS)."""
    errors: list[str] = []
    if not isinstance(entry, dict):
        return ["dataset entry must be a YAML/JSON object"]

    for field_name, text in _iter_prose_fields(entry):
        inv = _check_invisible_or_control(text)
        if inv:
            errors.append(f"{field_name}: {inv}")
        if HTML_TAG_RE.search(text):
            errors.append(f"{field_name}: contains angle brackets (< or >); plain text only")
        if PRIVATE_PATH_RE.search(text):
            errors.append(f"{field_name}: contains private workstation path")
        m = FORBIDDEN_ACCUSATORY_RE.search(text)
        if m:
            errors.append(
                f"{field_name}: contains accusatory/intent term {m.group(0)!r}; "
                "state only observable file/portal measurements and neutral scope limits"
            )

    # Enforce explicit scope boundary and practical downstream guidance
    limitation = str(entry.get("limitation") or "").strip()
    if len(limitation) < 25:
        errors.append("limitation: must state explicit scope boundary (>= 25 chars)")
    action = str(entry.get("recommended_action") or "").strip()
    if len(action) < 20:
        errors.append("recommended_action: must provide concrete downstream analyst guidance (>= 20 chars)")

    # Enforce profile-to-defect_class consistency
    prof = str(entry.get("profile") or "").strip()
    dcls = str(entry.get("defect_class") or "").strip()
    expected_cls = PROFILE_TO_DEFECT_CLASS.get(prof)
    if expected_cls and dcls and dcls != expected_cls:
        errors.append(
            f"defect_class={dcls!r} does not match profile={prof!r} (expected {expected_cls!r})"
        )

    # Validate sources URLs are strictly http(s) with no credentials or private hosts
    for i, src in enumerate(entry.get("sources") or []):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "")
        if not re.match(r"^https?://[A-Za-z0-9.-]+", url):
            errors.append(f"sources[{i}].url: must be a public http(s) URL")
        if "@" in url.split("/", 3)[2] if url.startswith(("http://", "https://")) and len(url.split("/", 3)) > 2 else False:
            errors.append(f"sources[{i}].url: must not embed credentials")
        if re.search(
            r"^https?://(?:localhost|0\.0\.0\.0|127\.|10\.|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.|169\.254\.|\[::1\])",
            url,
            re.I,
        ):
            errors.append(f"sources[{i}].url: private/loopback host not allowed")

    return errors


def main(argv: list[str] | None = None) -> int:
    import json
    import sys
    from pathlib import Path

    paths = [Path(p) for p in (argv if argv is not None else sys.argv[1:])]
    if not paths:
        print("Usage: dataset_copy_lint.py <dataset_dir_or_entry_json> ...", file=sys.stderr)
        return 2
    failed = 0
    for p in paths:
        ef = p / "entry.json" if p.is_dir() else p
        if not ef.is_file():
            print(f"[FAIL] {p}: missing entry.json", file=sys.stderr)
            failed += 1
            continue
        doc = json.loads(ef.read_text(encoding="utf-8"))
        errs = lint_dataset_entry_copy(doc)
        if errs:
            failed += 1
            print(f"[FAIL] {ef}:", file=sys.stderr)
            for err in errs:
                print(f"  - {err}", file=sys.stderr)
        else:
            print(f"[PASS] {ef}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
