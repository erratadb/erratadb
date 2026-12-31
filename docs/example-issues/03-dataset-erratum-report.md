> **Example Type:** Real Day-1 Public Dataset Erratum Showcase (Sex-Label Mismatch, Critical)
> **Grounded In Verified Registry Record:** `EDE-2026-0002` (`https://erratadb.org/dataset/EDE-2026-0002/`, Ed25519-signed `verified`, copy-lint passed)
> **Submission Channel:** Pull Request only (see `.github/PULL_REQUEST_TEMPLATE.md` and `https://erratadb.org/submit/#dataset-submit-guide`; archived narrative reference example)

---

### Public Portal or Repository

GEO

### Primary Accession ID

GSE203206

### Defect Class

sex_label_mismatch

### Proposed Severity

critical - Cohort-wide or comparator-level defect invalidating primary comparisons

### Affected File, Matrix, or Portal Endpoint

GSE203206_Subramaniam.ADRC_brain.metadata.tsv.gz & counts.tsv.gz

### Observable Primary Measurement (Headline Metric & Exact Counts; No Intent or Accusations)

- **Summary:** In NCBI GEO dataset GSE203206 (n = 47 human postmortem brain bulk RNA-seq samples, Homo sapiens), deposited SEX annotations match XIST and five Y-chromosome markers (RPS4Y1, DDX3Y, KDM5D, UTY, EIF1AY) in 8 of 8 Healthy controls, but are inverted in 38 of 39 Alzheimer's samples (16 labelled F show XY expression; 22 labelled M show XX expression).
- **Headline metric (Alzheimer's samples concordant with deposited SEX):**
  - Expected: 39 / 39 concordant
  - Observed: 1 / 39 concordant (38 inverted; 8 / 8 controls match)
  - Overall evaluable cohort: 9 / 47 concordant, 38 / 47 discordant (discordance rate 0.8085; 0 ambiguous samples)
- **Measurement rule & separation:** Library-size-normalized log2(CPM + 1) expression shows a 4.43 log2-unit (4.425 verified) empty separation gap between XX and XY clusters on (XIST - median Y-core), using thresholds xist_high_lcpm = 5.2, xist_low_lcpm = 5.1, y_high_lcpm = 3.2, y_low_lcpm = 1.8, and min_axis_margin = 2.0 (profile `sex-label-mismatch-v1`).
- **Representative verified rows from the offline slice (`slice.json`, SHA-256 `5713846d50c0b1eb9012dcefa2f7d7b178ff3c513720c6296526985d11e83675`):**
  - `C_4870_OL_RNA_S68` (Healthy, deposited `F`): XIST log2CPM `10.12`, Y-core median `0.48` (Concordant XX)
  - `C_4942_OL_RNA_S90` (Healthy, deposited `M`): XIST log2CPM `4.00`, Y-core median `5.21` (Concordant XY)
  - `E_4920_OL_RNA_S1` (Alzheimers, deposited `M`): XIST log2CPM `10.18`, Y-core median `0.57` (Discordant XX: high XIST, low Y)
  - `E_5000_OL_RNA_S58` (Alzheimers, deposited `F`): XIST log2CPM `4.10`, Y-core median `4.34` (Discordant XY: Y+, low XIST)

### Explicit Scope Boundaries & Limitations

This check compares deposited SEX metadata directly against measured XIST and Y-chromosome transcript counts in the public GEO deposit. It cannot determine whether the inversion occurred during clinical table coding, recoding, or file export, nor does it establish specimen identity beyond the public matrix.

### Public Source URLs, Retrieval Dates & SHA-256 Digests

- `GSE203206_Subramaniam.ADRC_brain.counts.tsv.gz`
  - URL: `https://ftp.ncbi.nlm.nih.gov/geo/series/GSE203nnn/GSE203206/suppl/GSE203206_Subramaniam.ADRC_brain.counts.tsv.gz`
  - Retrieved (UTC): `2026-12-19` | Size: `9327140` bytes
  - SHA-256: `e130592a192fae30fc49a4ee736ae3297c6adb400dfc168cd7618914ece5f727`
- `GSE203206_Subramaniam.ADRC_brain.metadata.tsv.gz`
  - URL: `https://ftp.ncbi.nlm.nih.gov/geo/series/GSE203nnn/GSE203206/suppl/GSE203206_Subramaniam.ADRC_brain.metadata.tsv.gz`
  - Retrieved (UTC): `2026-12-19` | Size: `1890` bytes
  - SHA-256: `2b5256d5475725e1bf78940f31e4ded5626cda050a2d6f3ce13cb5e3bb17a4bd`
- Bounded offline verification slice (`datasets/2026/EDE-2026-0002/slice.json`)
  - SHA-256: `5713846d50c0b1eb9012dcefa2f7d7b178ff3c513720c6296526985d11e83675`
- Primary portal record: `https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE203206` (verified live HTTP 200 byte-length match on NCBI GEO FTP on `2026-12-22`).

### Recommended Downstream Action

Verify sample sex directly from XIST and Y-chromosome markers before fitting sex-adjusted differential expression models on GSE203206; using the unmodified deposited SEX column can induce spurious sex-chromosome hits (such as Y-linked RPS4Y1) in sex-adjusted disease-vs-control contrasts.

### Linked Published Studies Using GSE203206 (Informational Context)

- Caldwell et al. (2022), *Molecular Brain* (`PMC9559068`, `https://pmc.ncbi.nlm.nih.gov/articles/PMC9559068/`): Primary study depositing GSE203206 and modelling sex in differential expression.
- *Frontiers in Neurology* (2023) (`PMC10086260`, `https://pmc.ncbi.nlm.nih.gov/articles/PMC10086260/`): Secondary reanalysis using GSE203206 with sex included in the design.
- *Molecular Neurobiology* (2026) (`PMC13653902`, `https://pmc.ncbi.nlm.nih.gov/articles/PMC13653902/`): Independent reanalysis loading the deposited GSE203206 dataset.
- Verified ErrataDB dataset record: `https://erratadb.org/dataset/EDE-2026-0002/`
