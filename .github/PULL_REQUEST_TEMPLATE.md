## ErrataDB Submission Checklist

### Software Advisory (`entries/<YYYY>/EDB-<YYYY>-<NNNN>/`)
- [ ] `entry.yaml` validates cleanly (`python scripts/validate_db.py`)
- [ ] Practical impact & exposure write-up is complete: exact `trigger_conditions` and caller reachability (default usage vs opt-in option, exposed vs immune wrappers), verified `empirical_impact` (or honest 0-wild-hit disclosure), and explicit `unaffected_regimes`
- [ ] `target.source_locations` uses symbol-anchored, version-pinned references (`path/to/file :: symbol (pkg version:lines)`)
- [ ] `breakage_scenarios` includes at least one concrete workflow with expected vs broken outcomes
- [ ] `workaround` includes a copy-pasteable `snippet` and honest `caveats` distinguishing exact uncorrupted fixes from avoidance/fail-fast workarounds
- [ ] `repro.R` or `repro.py` passes static safety scan (`python agents/static_scan.py <entry_dir>`) - zero network calls, zero external URLs, zero mocks, inline synthetic data only
- [ ] `env.yaml` pins exact package versions (`<= 6` packages, prebuilt binaries) AND sets `bioconductor_release` (`"X.Y"`, e.g. `"3.20"` or `"3.24"`) whenever `target.ecosystem == "bioconductor"`
- [ ] Optional `details.examples[]` emitted in `/tmp/work/result.json` alongside scalar `expected_value`/`actual_value` (1..12 test cases, `maxItems: 12` in `schema/verification.schema.json`, using generic fields `id`, `label`, `subject`, `tag`, `scenario`, `reported_value`, `expected_value`, and optional `metrics: [{label, reported, expected}]`; 1 case uses the single-metric proof slip + number line, while 2..12 cases automatically render the multi-case proof figure and multi-row per-version Docker comparison table)
- [ ] Optional `discovered_at` (`YYYY-MM-DD`) and `credit` attribution included where applicable
- [ ] Tested locally with `python runner/execute_mre.py <entry_dir>` (if Docker is available); do not hand-edit or self-sign `verification.json`

### Public Dataset / Portal Erratum (`datasets/<YYYY>/EDE-<YYYY>-<NNNN>/`)
- [ ] `entry.json` and bounded `slice.json` (`<= 64 KiB`, matching `slice_sha256`) validate cleanly (`python scripts/validate_db.py`)
- [ ] Copy passes Australian-defamation-safe editorial neutrality lint (`python agents/dataset_copy_lint.py <dataset_dir>`) - observable measurements only, explicit `limitation` (`>= 25` chars) and `recommended_action` (`>= 20` chars), zero accusations of intent, zero `<`/`>` angle brackets, zero em-dashes (`U+2014`)
- [ ] Every primary source lists its public `http(s)://` URL, retrieval date (`YYYY-MM-DD`), and 64-hex SHA-256 digest
- [ ] Offline slice reproduces cleanly (`python runner/verify_dataset.py --docker <dataset_dir>`)

### Paper Check (`papers/checks.yaml` or `papers/submissions/*.yaml`)
- [ ] Validates cleanly against `schema/paper-check.schema.json` (`python scripts/validate_db.py`)
- [ ] Uses a valid `evidence_tier` (`code_inspected`, `replay_verified`, `table_audited`, `literature_audited`, `corrigendum_published`, or `user_submitted` for private/closed code; self-attested assertions disallowed) and a public `https://` `evidence_url` (commit-pinned script URL, immutable replay artifact, or published corrigendum; no link shorteners or ephemeral pastebins)

### Community Patch (`entries/<YYYY>/<ID>/patches/`)
- [ ] Minimal audited unified diff (`PATCH-*.patch`) + metadata (`PATCH-*.yaml`) validating cleanly against `schema/patch.schema.json` and `verify-patch.yml` (clean `git apply --numstat`, zero binary/symlink/unsafe edits, matching SHA-256 digest)

### Formal Right of Reply (`entries/<YYYY>/<ID>/comments.yaml`)
- [ ] Validates cleanly against `schema/comment.schema.json` and `python agents/static_scan.py <entry_dir>`, with a verified `https://` `evidence_url` and zero em-dashes
