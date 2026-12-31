#!/usr/bin/env python3
"""Standalone public database schema & Ed25519 receipt validator for erratadb/erratadb.

Validates entries/, datasets/, papers/, updates/, subscriptions/, and Ed25519 signatures
against schema/*.json and keys/trusted_signers.json with zero private platform dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.dataset_copy_lint import lint_dataset_entry_copy
from agents.path_safety import assert_no_symlinks_between, discover_entry_dirs, resolve_contained_path
from agents.static_scan import strip_quote_aware_hash_comment
from scripts.sign_receipt import DEFAULT_TRUSTED_SIGNERS, load_trusted_signers, verify_verification_report

ALLOWED_FORK_HOSTS = {"github.com", "gitlab.com", "codeberg.org", "git.bioconductor.org"}
PATCH_HUNK_LINE_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
FORBIDDEN_DIFF_MODE_RE = re.compile(r"^(?:new file mode|old mode|new mode)\s+(?:100755|120000)\b", re.M)
PATCH_UNSAFE_CODE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("shell_exec", re.compile(r"\b(system|system2|subprocess|shell\.exec|popen|ctypes|cffi|pty)\b", re.I)),
    ("network_io", re.compile(r"\b(socket|socketConnection|urllib|urllib3|requests|httpx|aiohttp|curl|wget|download\.file|httr|httr2|RCurl|rvest)\b", re.I)),
    ("external_url", re.compile(r"https?://", re.I)),
    ("dynamic_eval", re.compile(r"\b(eval|exec|__import__|compile)\s*\(", re.I)),
    ("runtime_install", re.compile(r"\b(install\.packages|BiocManager::install|remotes::|devtools::|pak::)", re.I)),
]


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_validator(schema_name: str) -> Draft202012Validator:
    schema = json.loads((ROOT / "schema" / schema_name).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _validate_unified_diff_text(text: str, patch_label: str) -> list[str]:
    errs: list[str] = []
    lines = text.splitlines()
    if "GIT binary patch" in text or re.search(r"^Binary files .+ differ$", text, re.M):
        errs.append(f"{patch_label}: binary patches are disallowed")
    if FORBIDDEN_DIFF_MODE_RE.search(text):
        errs.append(f"{patch_label}: executable (100755) or symlink (120000) diff modes are disallowed")
    if not (any(ln.startswith("--- ") for ln in lines) and any(ln.startswith("+++ ") for ln in lines)):
        errs.append(f"{patch_label}: unified_diff patch must contain '--- ' and '+++ ' headers")
    for ln in lines:
        if ln.startswith(("--- ", "+++ ")):
            target_path = ln[4:].strip().split("\t", 1)[0]
            if target_path != "/dev/null" and (target_path.startswith("/") or ".." in Path(target_path).parts):
                errs.append(f"{patch_label}: unsafe diff header path '{target_path}'")
    added_code_lines: list[str] = []
    hunk_count = 0
    for ln in lines:
        if PATCH_HUNK_LINE_RE.match(ln):
            hunk_count += 1
        elif ln.startswith("+") and not ln.startswith("+++ "):
            added_code_lines.append(strip_quote_aware_hash_comment(ln[1:]))
    if hunk_count == 0:
        errs.append(f"{patch_label}: unified_diff patch must contain at least one valid '@@' hunk")
    git_proc = subprocess.run(["git", "apply", "--numstat", "-"], input=text, text=True, capture_output=True, timeout=10, check=False)
    if git_proc.returncode != 0:
        err_msg = (git_proc.stderr or "").strip().splitlines()[0] if git_proc.stderr else f"exit {git_proc.returncode}"
        errs.append(f"{patch_label}: 'git apply --numstat -' rejected patch: {err_msg}")
    added_src = "\n".join(added_code_lines)
    for rule_name, pat in PATCH_UNSAFE_CODE_RULES:
        if pat.search(added_src):
            errs.append(f"{patch_label}: added diff lines failed static safety rule '{rule_name}'")
    return errs


def validate_all(*, require_signed: bool = False) -> tuple[dict[str, int], list[str]]:
    errors: list[str] = []
    signers = load_trusted_signers(DEFAULT_TRUSTED_SIGNERS)

    entry_v = _load_validator("entry.schema.json")
    verif_v = _load_validator("verification.schema.json")
    vm_v = _load_validator("version-matrix.schema.json")
    ds_v = _load_validator("dataset-erratum.schema.json")
    ds_verif_v = _load_validator("dataset-verification.schema.json")
    paper_v = _load_validator("paper-check.schema.json")
    notice_v = _load_validator("external-notice.schema.json")
    comment_v = _load_validator("comment.schema.json")
    patch_v = _load_validator("patch.schema.json")
    update_v = _load_validator("update.schema.json")
    sub_v = _load_validator("subscription.schema.json")

    counts = {"entries": 0, "datasets": 0, "papers": 0, "notices": 0, "patches": 0, "comments": 0}
    valid_entry_ids: set[str] = set()

    # 1. Software entries
    entries_root = ROOT / "entries"
    if entries_root.is_dir():
        for edir in discover_entry_dirs(entries_root):
            counts["entries"] += 1
            try:
                eyaml = resolve_contained_path(edir, "entry.yaml", must_exist=True, field_name="entry.yaml")
                entry = yaml.safe_load(eyaml.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{edir}: {exc}")
                continue
            for err in sorted(entry_v.iter_errors(entry), key=lambda e: list(e.path)):
                errors.append(f"{eyaml} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
            eid = str((entry or {}).get("id") or "")
            if eid:
                valid_entry_ids.add(eid)
            if require_signed and eid.startswith("EDB-DRAFT-"):
                errors.append(f"{edir}: --require-signed rejects unpromoted draft ID '{eid}' on main")

            # Require explicit bioconductor_release in env.yaml for Bioconductor entries
            if str(((entry or {}).get("target") or {}).get("ecosystem") or "").strip().lower() == "bioconductor":
                env_rel = str(((entry or {}).get("reproduction") or {}).get("env_file") or "env.yaml")
                try:
                    env_p = resolve_contained_path(edir, env_rel, must_exist=True, field_name="reproduction.env_file")
                    env_doc = yaml.safe_load(env_p.read_text(encoding="utf-8")) or {}
                    bioc_rel = str(env_doc.get("bioconductor_release") or "").strip()
                    if not bioc_rel or not re.fullmatch(r"[0-9]+\.[0-9]+", bioc_rel):
                        errors.append(
                            f"{env_p}: 'bioconductor_release' (e.g. '3.20' or '3.24') is required when target.ecosystem is 'bioconductor'"
                        )
                except Exception as exc:
                    errors.append(f"{edir}: failed checking env.yaml bioconductor_release ({exc})")

            badge = ((entry or {}).get("verification") or {}).get("badge")
            rep_rel = str(((entry or {}).get("verification") or {}).get("report_file") or "verification.json")
            try:
                vpath = resolve_contained_path(edir, rep_rel, must_exist=False, field_name="verification.report_file")
            except ValueError as exc:
                errors.append(f"{edir}: {exc}")
                continue
            if require_signed and badge not in ("verified", "workaround_verified"):
                errors.append(f"{edir}: --require-signed rejects unsigned/pending badge='{badge}' on main")
            if vpath.is_file():
                verif = json.loads(vpath.read_text(encoding="utf-8"))
                for err in sorted(verif_v.iter_errors(verif), key=lambda e: list(e.path)):
                    errors.append(f"{vpath} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
                if badge in ("verified", "workaround_verified"):
                    if require_signed or (verif.get("integrity") or {}).get("signature_status") == "signed_ed25519":
                        ok, msg = verify_verification_report(verif, trusted_signers=signers)
                        if not ok:
                            errors.append(f"{vpath}: {msg}")
                    spec_sha = _sha256_canonical({
                        k: v for k, v in entry.items()
                        if k not in ("verification", "maintainer_status", "references")
                    })
                    digests = verif.get("input_digests") or {}
                    if digests.get("entry.yaml#scientific_spec") != spec_sha:
                        errors.append(f"{vpath}: input_digests[entry.yaml#scientific_spec] mismatch")
                    # Security (P0-2): Enforce policy_text_sha256 binding over title/summary/maintainer_status/references
                    policy_sha = _sha256_canonical({
                        "title": entry.get("title"),
                        "summary": entry.get("summary"),
                        "maintainer_status": entry.get("maintainer_status"),
                        "references": entry.get("references"),
                    })
                    if "policy_text_sha256" in digests:
                        if digests.get("policy_text_sha256") != policy_sha:
                            errors.append(
                                f"{vpath}: input_digests[policy_text_sha256] mismatch "
                                f"(title/summary/maintainer_status/references modified without Stage 4 re-signing)"
                            )
                    elif require_signed:
                        errors.append(
                            f"{vpath}: --require-signed requires input_digests[policy_text_sha256] "
                            f"binding title/summary/maintainer_status/references"
                        )
            elif badge in ("verified", "workaround_verified"):
                errors.append(f"{edir}: badge='{badge}' requires {rep_rel}")

            vm_path = edir / "version_matrix.yaml"
            if vm_path.is_file():
                vm_doc = yaml.safe_load(vm_path.read_text(encoding="utf-8"))
                for err in sorted(vm_v.iter_errors(vm_doc), key=lambda e: list(e.path)):
                    errors.append(f"{vm_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")

            cmt_path = edir / "comments.yaml"
            if cmt_path.is_file():
                counts["comments"] += 1
                cmt_doc = yaml.safe_load(cmt_path.read_text(encoding="utf-8"))
                for err in sorted(comment_v.iter_errors(cmt_doc), key=lambda e: list(e.path)):
                    errors.append(f"{cmt_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")

            pdir = edir / "patches"
            if pdir.is_dir():
                for pyaml in sorted(pdir.glob("*.yaml")):
                    counts["patches"] += 1
                    pdoc = yaml.safe_load(pyaml.read_text(encoding="utf-8"))
                    for err in sorted(patch_v.iter_errors(pdoc), key=lambda e: list(e.path)):
                        errors.append(f"{pyaml} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")

    # 2. Dataset errata
    ds_root = ROOT / "datasets"
    if ds_root.is_dir():
        for ej_path in sorted(ds_root.glob("*/*/entry.json")):
            counts["datasets"] += 1
            ddir = ej_path.parent
            assert_no_symlinks_between(ds_root, ej_path, field_name="dataset_entry")
            ej = json.loads(ej_path.read_text(encoding="utf-8"))
            for err in sorted(ds_v.iter_errors(ej), key=lambda e: list(e.path)):
                errors.append(f"{ej_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
            did = str((ej or {}).get("id") or "")
            if did:
                valid_entry_ids.add(did)
            if require_signed and did.startswith("EDE-DRAFT-"):
                errors.append(f"{ddir}: --require-signed rejects unpromoted draft ID '{did}' on main")
            errors.extend(f"{ej_path}: {e}" for e in lint_dataset_entry_copy(ej))
            slice_path = ddir / "slice.json"
            if not slice_path.is_file():
                errors.append(f"{ddir}: missing slice.json")
            else:
                if _sha256_file(slice_path) != ej.get("slice_sha256"):
                    errors.append(f"{ddir}: slice_sha256 mismatch")
            dv_path = ddir / "verification.json"
            if dv_path.is_file():
                dv = json.loads(dv_path.read_text(encoding="utf-8"))
                for err in sorted(ds_verif_v.iter_errors(dv), key=lambda e: list(e.path)):
                    errors.append(f"{dv_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
                if require_signed or (dv.get("integrity") or {}).get("signature_status") == "signed_ed25519":
                    ok, msg = verify_verification_report(dv, trusted_signers=signers)
                    if not ok:
                        errors.append(f"{dv_path}: {msg}")
            elif require_signed:
                errors.append(f"{ddir}: --require-signed set but verification.json is missing")

    # 3. Papers, notices, updates, subscriptions
    paper_schema_raw = json.loads((ROOT / "schema" / "paper-check.schema.json").read_text(encoding="utf-8"))
    paper_record_schema = {
        "$schema": paper_schema_raw.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$defs": paper_schema_raw.get("$defs", {}),
        "$ref": "#/$defs/PaperCheckRecord",
    }
    paper_record_v = Draft202012Validator(paper_record_schema, format_checker=FormatChecker())

    papers_root = ROOT / "papers"
    raw_paper_checks: list[tuple[Path, dict[str, Any]]] = []
    if papers_root.is_dir():
        for pfile in sorted(papers_root.rglob("*")):
            if not pfile.is_file() and not pfile.is_symlink():
                continue
            assert_no_symlinks_between(papers_root, pfile, field_name="papers_path")
            rel_posix = pfile.relative_to(ROOT).as_posix()
            allowed_paper_path = (
                rel_posix in ("papers/checks.yaml", "papers/external_notices.yaml", "papers/README.md", "papers/submissions/.gitkeep", "papers/replays/.gitkeep")
                or (rel_posix.startswith("papers/replays/") and pfile.parent == papers_root / "replays" and pfile.suffix == ".json")
                or (rel_posix.startswith("papers/submissions/") and pfile.parent == papers_root / "submissions" and pfile.suffix == ".yaml")
            )
            if not allowed_paper_path:
                errors.append(f"{rel_posix}: disallowed file path or extension under papers/")

    checks_path = ROOT / "papers" / "checks.yaml"
    if checks_path.is_file():
        doc = yaml.safe_load(checks_path.read_text(encoding="utf-8"))
        for err in sorted(paper_v.iter_errors(doc), key=lambda e: list(e.path)):
            errors.append(f"{checks_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
        for item in (doc or {}).get("checks") or []:
            if isinstance(item, dict):
                raw_paper_checks.append((checks_path, item))

    submissions_dir = ROOT / "papers" / "submissions"
    if submissions_dir.is_dir():
        for sub_file in sorted(submissions_dir.glob("*.yaml")):
            try:
                sub_doc = yaml.safe_load(sub_file.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{sub_file}: YAML parse error: {exc}")
                continue
            if not isinstance(sub_doc, dict) or "checks" in sub_doc:
                errors.append(f"{sub_file}: submission file must be a single PaperCheckRecord mapping")
                continue
            for err in sorted(paper_record_v.iter_errors(sub_doc), key=lambda e: list(e.path)):
                errors.append(f"{sub_file} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
            if not sub_doc.get("id") or not sub_doc.get("checked_at"):
                errors.append(f"{sub_file}: submission YAML must include id and checked_at")
            else:
                raw_paper_checks.append((sub_file, sub_doc))

    seen_check_ids: set[str] = set()
    seen_entry_urls: set[tuple[str, str]] = set()
    seen_entry_dois: set[tuple[str, str]] = set()
    seen_entry_pmcids: set[tuple[str, str]] = set()
    state_to_tiers = {
        "replay_verified": {"replay_verified"},
        "code_verified": {"code_inspected", "corrigendum_published"},
        "table_audited": {"table_audited"},
        "literature_audited": {"literature_audited"},
        "user_submitted": {"user_submitted"},
    }
    for src_path, item in raw_paper_checks:
        cid = str(item.get("id") or "").strip()
        eid = str(item.get("entry_id") or "").strip()
        tier = str(item.get("evidence_tier") or "").strip()
        vstate = str(item.get("verification_state") or "").strip()
        ev_url = str(item.get("evidence_url") or "").strip()
        paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}

        if cid:
            if cid in seen_check_ids:
                errors.append(f"{src_path}: duplicate paper check id '{cid}'")
            seen_check_ids.add(cid)
        if eid and valid_entry_ids and eid not in valid_entry_ids:
            errors.append(f"{src_path} ({cid or 'unnamed'}): entry_id '{eid}' does not exist in entries/ or datasets/")
        if not re.match(r"^https://[^\s]+$", ev_url, flags=re.I):
            errors.append(f"{src_path} ({cid or 'unnamed'}): valid https:// evidence_url is required")
        allowed_tiers = state_to_tiers.get(vstate)
        if allowed_tiers is not None and tier not in allowed_tiers:
            errors.append(f"{src_path} ({cid or 'unnamed'}): verification_state '{vstate}' requires evidence_tier in {sorted(allowed_tiers)} (got '{tier}')")

        raw_url = str(paper.get("url") or "").strip().lower().rstrip("/")
        if eid and raw_url:
            pair = (eid, raw_url)
            if pair in seen_entry_urls:
                errors.append(f"{src_path} ({cid}): duplicate (entry_id, paper.url) pair ({eid}, {paper.get('url')})")
            seen_entry_urls.add(pair)
        raw_doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(paper.get("doi") or "").strip(), flags=re.I).rstrip("/").lower()
        if eid and raw_doi:
            dpair = (eid, raw_doi)
            if dpair in seen_entry_dois:
                errors.append(f"{src_path} ({cid}): duplicate (entry_id, paper.doi) pair ({eid}, {paper.get('doi')})")
            seen_entry_dois.add(dpair)
        pmcid = str(paper.get("pmcid") or "").strip().upper()
        if eid and pmcid:
            ppair = (eid, pmcid)
            if ppair in seen_entry_pmcids:
                errors.append(f"{src_path} ({cid}): duplicate (entry_id, paper.pmcid) pair ({eid}, {pmcid})")
            seen_entry_pmcids.add(ppair)

    counts["papers"] = len(raw_paper_checks)

    notices_path = ROOT / "papers" / "external_notices.yaml"
    if notices_path.is_file():
        doc = yaml.safe_load(notices_path.read_text(encoding="utf-8"))
        for err in sorted(notice_v.iter_errors(doc), key=lambda e: list(e.path)):
            errors.append(f"{notices_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")
        counts["notices"] = len((doc or {}).get("notices") or [])

    feed_path = ROOT / "updates" / "feed.yaml"
    if feed_path.is_file():
        doc = yaml.safe_load(feed_path.read_text(encoding="utf-8"))
        for err in sorted(update_v.iter_errors(doc), key=lambda e: list(e.path)):
            errors.append(f"{feed_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")

    sub_path = ROOT / "subscriptions" / "packages.yaml"
    if sub_path.is_file():
        doc = yaml.safe_load(sub_path.read_text(encoding="utf-8"))
        for err in sorted(sub_v.iter_errors(doc), key=lambda e: list(e.path)):
            errors.append(f"{sub_path} [{'.'.join(map(str, err.path)) or '<root>'}]: {err.message}")

    return counts, errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ErrataDB public registry schemas and Ed25519 receipts.")
    parser.add_argument("--require-signed", action="store_true", help="Require valid Ed25519 signatures on all verified records.")
    args = parser.parse_args()

    counts, errors = validate_all(require_signed=args.require_signed)
    if errors:
        print("VALIDATION FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(
        f"OK: {counts['entries']} entries, {counts['datasets']} datasets, "
        f"{counts['papers']} paper checks, {counts['notices']} external notices validated cleanly."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
