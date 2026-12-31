# ErrataDB R / Bioconductor Sandbox Base Image (default Bioconductor Release 3.20 / R 4.4)
# Override with `--build-arg BIOC_RELEASE=3_24 --build-arg P3M_CRAN_SNAPSHOT=latest` for newer Bioconductor releases.
# Pins an immutable date-stamped Posit Public Package Manager (P3M) Linux binary snapshot
# rather than moving `latest`, so CRAN/Bioconductor environments reconstruct deterministically.
ARG BIOC_RELEASE=3_20
FROM bioconductor/bioconductor_docker:RELEASE_${BIOC_RELEASE}

ARG P3M_CRAN_SNAPSHOT=2025-04-01
ENV R_REMOTES_NO_ERRORS_FROM_WARNINGS=true \
    BIOCMANAGER_QUIET=true \
    BIOCONDUCTOR_USE_CONTAINER_REPOSITORY=TRUE

# Preserve the base image's /usr/local/lib/R/etc/Rprofile.site (HTTPUserAgent & Bioconductor container
# binary configuration) and append dynamic OS-codename P3M CRAN snapshot + container repo settings
# without wiping non-CRAN repositories, then ensure jsonlite + BiocManager are available offline.
RUN set -eu; \
  CODENAME="$(awk -F= '/^VERSION_CODENAME=/{gsub(/"/, "", $2); print tolower($2); exit}' /etc/os-release 2>/dev/null || true)"; \
  CODENAME="$(printf '%s' "${CODENAME}" | tr -cd 'a-z0-9')"; \
  if [ -z "${CODENAME}" ]; then CODENAME="noble"; fi; \
  case "${P3M_CRAN_SNAPSHOT}" in \
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]|latest) ;; \
    *) echo "Invalid P3M_CRAN_SNAPSHOT: ${P3M_CRAN_SNAPSHOT}" >&2; exit 1 ;; \
  esac; \
  ERRATADB_P3M_CRAN_URL="https://packagemanager.posit.co/cran/__linux__/${CODENAME}/${P3M_CRAN_SNAPSHOT}"; \
  export ERRATADB_P3M_CRAN_URL; \
  mkdir -p /usr/local/lib/R/etc; \
  printf '\n# ErrataDB P3M CRAN snapshot and Bioconductor container binary repository settings\nlocal({\n  r <- unlist(getOption("repos"))\n  if (is.null(r) || length(r) == 0L) r <- character()\n  r["CRAN"] <- "%s"\n  options(repos = r, BIOCONDUCTOR_USE_CONTAINER_REPOSITORY = TRUE, download.file.method = "libcurl")\n  ua <- getOption("HTTPUserAgent")\n  if (is.null(ua) || !nzchar(as.character(ua)[1L])) {\n    options(HTTPUserAgent = sprintf("R/%%s R (%%s)", getRversion(), paste(getRversion(), R.version["platform"], R.version["arch"], R.version["os"])))\n  }\n})\n' "${ERRATADB_P3M_CRAN_URL}" >> /usr/local/lib/R/etc/Rprofile.site; \
  Rscript -e ' \
    if (!requireNamespace("jsonlite", quietly = TRUE)) install.packages("jsonlite"); \
    if (!requireNamespace("BiocManager", quietly = TRUE)) install.packages("BiocManager"); \
  '; \
  mkdir -p /entry /env/rlib /tmp/work && chmod 1777 /tmp/work

WORKDIR /tmp/work
