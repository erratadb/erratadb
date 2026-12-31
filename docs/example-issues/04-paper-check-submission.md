> **Example Type:** Real Day-1 Paper Check Submission Showcase (Verified Safe Control)
> **Grounded In Verified Registry Record:** `PC-2026-0002` (`papers/checks.yaml` + `papers/replays/PC-2026-0002.json`)
> **Submission Channel:** Pull Request or Web Studio only (see `.github/PULL_REQUEST_TEMPLATE.md` and `https://erratadb.org/papers/#lookup`; archived narrative reference example)

---

### ErrataDB Advisory ID (EDB or EDE)

EDB-2026-0001

### Paper Check Status

safe

### Paper Title

Myasthenia gravis-specific aberrant neuromuscular gene expression by medullary thymic epithelial cells in thymoma

### Authors

Yasumizu Y, Ohkura N, Murata H, et al.

### Venue and Year (Optional)

Nature Communications (2022)

### Paper URL

https://pmc.ncbi.nlm.nih.gov/articles/PMC9305039/

### DOI / PMCID / PMID (Optional)

DOI: 10.1038/s41467-022-31951-8 | PMCID: PMC9305039 | PMID: 35869073

### Evidence Tier (Engine-Verified Only; Self-Attested Disallowed)

replay_verified

### Concise 1-Sentence Reason (5-280 characters)

Published DEG tables exported unshrunk DESeq2::results() MLEs rather than lfcShrink() output, keeping published tables unaffected.

### Public Evidence URL (REQUIRED for all Paper Checks)

https://erratadb.org/api/v1/papers/replays/PC-2026-0002.json

### Checked By (Name, optional @handle / ORCID)

Ben Kamholtz (@bennybuoy, 0009-0002-7144-2239)

### Authorship

- [ ] I am an author of this paper

### Additional Technical Notes (Optional)

- **Replay cohort & units:** Exact published replay on `TCGA-THYM` primary tumors (`n = 117`: `34 MG YES` vs `83 MG NO`; design `~ primary_pathology_history_myasthenia_gravis`; `rowMeans(counts) >= 5`; `25,501` genes tested; `2,219` Cook's-replaced genes).
- **Source archive & code:** Author repository `https://github.com/yyoshiaki/MG_thymoma_Manuscript_2021`, input count archive `THYM_clean.rds` (SHA-256 `86083de1114bd50f17a4127d33db457aa302d0fc31ead0118cf75aa629fb6768`), Zenodo replay archive `https://doi.org/10.5281/zenodo.24976063`, audit dossier `https://whetstone.com.au/deseq2/papers/PMC9305039.html`.
- **Why Safe:** Author script `200703_TCGA_RNAseq.R` computes `res1 <- lfcShrink(ddsSE, contrast = ..., res = res, type = "normal")` at line 195, but never exports `res1`; published `DESeq2.res.csv` (line 81) and `EnhancedVolcano` plots (lines 197, 214, 234) export unshrunk `results(ddsSE)` estimates, keeping published tables unaffected by `EDB-2026-0001`.
- **Note for `code_inspected` submissions:** When submitting under `evidence_tier: code_inspected` (instead of an immutable `replay_verified` JSON artifact), supply a 40-character commit-pinned public script URL so `erratadb papers scan` can verify it deterministically (for example, as recorded in `papers/replays/PC-2026-0007.json`: `https://github.com/calhounr/Prdm16-controls-smooth-muscle-cell-fate-in-atherosclerosis/blob/82729c5b539cdc6f2725a12d51685c14f773f55a/Aorta_Prdm16_SMC_iKO_cKO_bulk_rna_sequencing_analysis_script.Rmd#L338-L382`, paired with `https://erratadb.org/api/v1/papers/replays/PC-2026-0007.json`).
