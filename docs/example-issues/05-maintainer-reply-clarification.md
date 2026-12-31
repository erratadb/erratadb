> **ILLUSTRATIVE FORMAT TEMPLATE ONLY - DO NOT FILE AS-IS**
>
> This document is a **format example** showing how an upstream package maintainer can submit a Right-of-Reply release-fix update or technical clarification using `.github/ISSUE_TEMPLATE/maintainer-reply.yml`.
> It is grounded solely in verified public Bioconductor git fix metadata from `EDB-2026-0010` (`entries/2026/EDB-2026-0010/entry.yaml` and `version_matrix.yaml`). It is **NOT** a statement authored by the `limma` maintainer and contains **zero** attributed quotes. Never impersonate an upstream maintainer or file this template on another person's behalf.

---

### ErrataDB Entry ID or Package / Accession Name

EDB-2026-0010

### Update Type

Patched in release / devel (provide version & commit)

### Maintainer Name, Affiliation / Role & Official Handle or ORCID (Optional)

[Illustrative template - replace with verified maintainer name, affiliation/role, and official GitHub/Bioconductor handle or ORCID]

### Fixed Versions & Commit / PR URLs (Optional)

- Bioconductor 3.24 release: `limma 4.0.1` (commit `f71c462`, 17 Dec 2026)
- Bioconductor 3.25 devel: `limma 4.1.2` (commit `36d1922`, 2 Dec 2026; `https://code.bioconductor.org/browse/limma/commit/36d1922`)
- Upstream repository: `https://git.bioconductor.org/packages/limma`

### Details, Technical Clarification, Counter-MRE, or Preferred Subscription Channel

*(Example structured body showing the exact information ErrataDB maintainers need to verify a release fix, update `maintainer_status`, re-run `upstream_watch`, and record a verified `maintainer` response:)*

- **Fix summary:** In `R/removeBatchEffect.R :: removeBatchEffect()`, deferred `as.matrix(x)` coercion until after `lmFit(x, ...)` so `lmFit()` extracts embedded precision weights (`x$weights`) via `getEAWP(x)` when passed an `EList` or `MAList`, restoring pre-`3.56.2` behavior.
- **Release & backport coverage:**
  - Fixed in Bioconductor devel `limma 4.1.2` (commit `36d1922`).
  - Backported to Bioconductor 3.24 release `limma 4.0.1` (commit `f71c462`).
  - Affected window: `>= 3.56.2, < 4.0.1` on release branches and `4.1.0`-`4.1.1` on early devel (verified `not_reproduced` on `4.0.1` in `entries/2026/EDB-2026-0010/version_matrix.yaml`, with `max_abs_log2_error_vs_weighted_ols_ref = 0` vs `0.8257` on affected versions).
- **Guidance for users on older pinned environments:** Labs locked to Bioconductor `3.17`-`3.24.0` (`limma 3.56.2`-`4.0.0`) remain exposed unless they upgrade to `limma >= 4.0.1`, pass `weights = el$weights` explicitly to `removeBatchEffect(el$E, ..., weights = el$weights)`, or apply the backport diff (`PATCH-001`, staged at `https://github.com/bennybuoy/limma-bioc-fixes/pull/2`).
- **Optional subscription preference:** `[e.g., rss_only via https://erratadb.org/feeds/packages/limma.xml, or webhook]`

### Primary Reference Links (Verified Public Metadata)

- ErrataDB advisory: `https://erratadb.org/entry/EDB-2026-0010/`
- Bioconductor commit (`36d1922`): `https://code.bioconductor.org/browse/limma/commit/36d1922`
- Bioconductor package git repository: `https://git.bioconductor.org/packages/limma`
