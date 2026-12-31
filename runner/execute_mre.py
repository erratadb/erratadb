#!/usr/bin/env python3
"""Two-stage isolated Docker sandbox runner for ErrataDB MREs.

Stage A (Prep, dependency_prep_network=true, official registries only; ZERO user MRE code mounted):
  Installs explicitly pinned dependencies from env.yaml into a deterministic cached host directory.
  Wildcard `*` package versions are rejected.
  Python enforces `--only-binary=:all:` so no untrusted setup.py executes during prep.
  R checks installed package versions via `installed.packages()` / `packageDescription()` BEFORE
  loading any package (avoiding `.onLoad` execution during version checks) and forwards explicit
  `bioconductor_release` to `BiocManager::install(version = ...)`.

Stage B (Exec, mre_execution_network=false, --network=none --read-only --cap-drop=ALL --user 65534:65534):
  Stages ONLY declared manifest files (`entry.yaml`, `env.yaml`, `repro.*`, optional `reproduction.patch_file`)
  into an ephemeral read-only staging directory after running static safety scans on EVERY staged
  executable file, hashes EVERY staged file into `input_digests.manifest_files`, mounts ONLY that
  staging dir into `/workspace:ro`, runs the MRE (plus a genuine second container run when a
  standalone `reproduction.patch_file` exists), independently verifies `target.package` installation,
  and emits `verification.json` with separated execution vs scientific audit status.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.path_safety import resolve_contained_path
from agents.static_scan import MAX_ENV_PACKAGES, check_target_package_referenced, scan_source_by_lang
from scripts.sign_receipt import sign_verification_report

CACHE_ROOT = ROOT / ".erratadb-cache" / "envs"

RESULT_BEGIN = "---ERRATADB_RESULT_JSON_BEGIN---"
RESULT_END = "---ERRATADB_RESULT_JSON_END---"
PKGS_BEGIN = "---ERRATADB_PKGS_JSON_BEGIN---"
PKGS_END = "---ERRATADB_PKGS_JSON_END---"
RUNTIME_BEGIN = "---ERRATADB_RUNTIME_BEGIN---"
RUNTIME_END = "---ERRATADB_RUNTIME_END---"

SAFE_PKG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_REL_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_PY_EXACT_PIN = re.compile(r"^(?:==\s*)?([0-9]+(?:\.[0-9]+){1,3}(?:\.?(?:a|b|rc|post|dev)[0-9]+)?)$")
SAFE_R_VER = re.compile(r"^[0-9]+([.\-][0-9]+){0,3}$")
SAFE_BIOC_RELEASE = re.compile(r"^[0-9]+\.[0-9]+$")
SAFE_CRAN_SNAPSHOT_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
SAFE_CRAN_SNAPSHOT = re.compile(r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|latest)$")
DEFAULT_P3M_CRAN_SNAPSHOT = "2025-04-01"
MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # 2 MiB hard host buffer cap per stream

VERSION_STATUSES = ("reproduced", "not_reproduced", "api_incompatible", "install_unavailable")


class StageAInstallError(RuntimeError):
    """Raised when Stage A fails to resolve or install a prebuilt binary for the requested environment."""


_API_INCOMPAT_RE = re.compile(
    "|".join(
        (
            r"\bAttributeError\b",
            r"\bTypeError\b",
            r"\bImportError\b",
            r"\bModuleNotFoundError\b",
            r"\bNameError\b",
            r"unexpected keyword argument",
            r"missing \d+ required positional argument",
            r"takes \d+(?: to \d+)? positional arguments?",
            r"got multiple values for argument",
            r"has no attribute\b",
            r"cannot import name\b",
            r"could not find function",
            r"unused argument",
            r"is not an exported object from",
            r"there is no package called",
            r"formal argument .* matched by multiple actual arguments",
            r"unable to find an inherited method for function",
        )
    ),
    re.IGNORECASE,
)


def safe_entry_file(entry_dir: Path, rel_name: str, field_name: str) -> Path:
    if not isinstance(rel_name, str) or not SAFE_REL_FILE.match(rel_name):
        raise ValueError(f"Unsafe filename in {field_name}: {rel_name!r}")
    return resolve_contained_path(entry_dir, rel_name, allow_subdirs=False, field_name=field_name)


def load_config() -> dict[str, Any]:
    return json.loads((ROOT / "erratadb.config.json").read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_canonical_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def extract_delimited_block(
    text: str,
    begin: str,
    end: str,
    *,
    json_block: bool = False,
) -> str | None:
    pattern = re.compile(re.escape(begin) + r"\s*(.*?)\s*" + re.escape(end), re.DOTALL)
    matches = [m.strip() for m in pattern.findall(text)]
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    # Fail closed if multiple delimited blocks disagree (prevents stdout spoofing)
    if len(set(matches)) == 1:
        return matches[0]
    if json_block:
        canon_vals: set[str] = set()
        for blk in matches:
            try:
                canon_vals.add(json.dumps(json.loads(blk), sort_keys=True, separators=(",", ":")))
            except Exception:
                return None
        if len(canon_vals) == 1:
            return matches[-1]
    return None


def _split_wrapper_tail(output: str, sentinel: str | None) -> tuple[str, str]:
    """Separate untrusted script stdout from post-script container wrapper output using an unforgeable per-run nonce."""
    if sentinel and sentinel in output:
        head, tail = output.split(sentinel, 1)
        return head, tail
    return output, output


def resolve_pkg_cache_dir() -> Path:
    """Resolve persistent local package tarball & registry metadata cache directory.

    Prefers ERRATADB_PKG_CACHE_DIR, then /mnt/ioDrive1/scratch/erratadb-pkg-cache when
    the fast scratch drive is available, otherwise ~/.cache/erratadb-pkg-cache.
    """
    override = os.environ.get("ERRATADB_PKG_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    io_scratch = Path("/mnt/ioDrive1/scratch")
    if io_scratch.is_dir() and os.access(io_scratch, os.W_OK):
        return io_scratch / "erratadb-pkg-cache"
    return Path.home() / ".cache" / "erratadb-pkg-cache"


def get_r2_cache_config() -> tuple[str | None, str | None]:
    """Return optional (https_base_url, bearer_token) for ErrataDB's private Cloudflare R2 package cache."""
    raw_url = os.environ.get("ERRATADB_R2_CACHE_URL", "").strip().rstrip("/")
    if not raw_url:
        return None, None
    if not raw_url.startswith("https://"):
        raise ValueError(f"ERRATADB_R2_CACHE_URL must use https://, got {raw_url!r}")
    token = os.environ.get("ERRATADB_R2_CACHE_TOKEN", "").strip() or None
    return raw_url, token


def resolve_r_sandbox_image(bioc_release: str | None, default_image: str) -> tuple[str, str]:
    """Resolve (image, digest) for R sandbox: explicit ERRATADB_R_IMAGE > matching local erratadb-sandbox-r:bioc-<rel> > default."""
    explicit = os.environ.get("ERRATADB_R_IMAGE", "").strip()
    if explicit:
        return explicit, docker_image_digest(explicit)
    rel = str(bioc_release or "").strip()
    if rel and SAFE_BIOC_RELEASE.match(rel):
        cand = f"erratadb-sandbox-r:bioc-{rel}"
        try:
            return cand, docker_image_digest(cand)
        except Exception:
            pass
    return default_image, docker_image_digest(default_image)


def _stage_a_cache_docker_args() -> list[str]:
    """Build Stage A Docker volume + env args for the local tarball cache and optional private R2 mirror.

    Strictly mounted ONLY into Stage A dependency-prep containers (NEVER into air-gapped Stage B).
    """
    pkg_cache = resolve_pkg_cache_dir()
    (pkg_cache / "tarballs" / "bioc").mkdir(parents=True, exist_ok=True)
    (pkg_cache / "tarballs" / "cran").mkdir(parents=True, exist_ok=True)
    args = ["-v", f"{pkg_cache.resolve()}:/pkgcache:rw"]
    r2_url, r2_tok = get_r2_cache_config()
    if r2_url:
        args.extend(["-e", f"ERRATADB_R2_CACHE_URL={r2_url}"])
    if r2_tok:
        args.extend(["-e", f"ERRATADB_R2_CACHE_TOKEN={r2_tok}"])
    return args


def _r_cached_tarball_helper() -> str:
    """R helper defining erratadb_fetch_tarball(pkg, ver, bioc_ver) checking:
    1) local /pkgcache/tarballs, 2) optional private R2 mirror, 3) upstream Bioconductor/CRAN (caching on hit).
    """
    return (
        "erratadb_fetch_tarball <- function(pkg, ver, bioc_ver = '') { "
        "  r2_base <- trimws(Sys.getenv('ERRATADB_R2_CACHE_URL', '')); "
        "  r2_tok <- trimws(Sys.getenv('ERRATADB_R2_CACHE_TOKEN', '')); "
        "  fetch_r2 <- function(rel_key, dest) { "
        "    if (!nzchar(r2_base)) return(FALSE); "
        "    u <- paste0(sub('/+$', '', r2_base), '/', rel_key); "
        "    hdr <- if (nzchar(r2_tok)) c('-H', paste0('Authorization: Bearer ', r2_tok)) else character(0); "
        "    rc <- suppressWarnings(system2('curl', c('-fsSL', '--max-time', '45', hdr, '-o', dest, u), stdout = FALSE, stderr = FALSE)); "
        "    isTRUE(rc == 0L) && file.exists(dest) && file.info(dest)$size > 100 "
        "  }; "
        "  save_cache <- function(src, dst) { "
        "    tryCatch({ "
        "      dir.create(dirname(dst), recursive = TRUE, showWarnings = FALSE); "
        "      tmp_dst <- paste0(dst, '.tmp.', Sys.getpid()); "
        "      if (file.copy(src, tmp_dst, overwrite = TRUE)) file.rename(tmp_dst, dst) "
        "    }, error = function(e) NULL) "
        "  }; "
        "  if (nzchar(bioc_ver)) { "
        "    rel_key <- sprintf('tarballs/bioc/%s/%s_%s.tar.gz', bioc_ver, pkg, ver); "
        "    cpath <- file.path('/pkgcache', rel_key); "
        "    if (file.exists(cpath) && file.info(cpath)$size > 100) return(cpath); "
        "    tf <- tempfile(fileext = '.tar.gz'); "
        "    if (fetch_r2(rel_key, tf)) { save_cache(tf, cpath); return(tf) }; "
        "    bioc_tar <- sprintf('https://bioconductor.org/packages/%s/bioc/src/contrib/%s_%s.tar.gz', bioc_ver, pkg, ver); "
        "    ok <- tryCatch({ download.file(bioc_tar, tf, mode = 'wb', quiet = TRUE); file.exists(tf) && file.info(tf)$size > 100 }, error = function(e) FALSE); "
        "    if (isTRUE(ok)) { save_cache(tf, cpath); return(tf) } "
        "  }; "
        "  rel_cran <- sprintf('tarballs/cran/%s_%s.tar.gz', pkg, ver); "
        "  cpath_c <- file.path('/pkgcache', rel_cran); "
        "  if (file.exists(cpath_c) && file.info(cpath_c)$size > 100) return(cpath_c); "
        "  tf <- tempfile(fileext = '.tar.gz'); "
        "  if (fetch_r2(rel_cran, tf)) { save_cache(tf, cpath_c); return(tf) }; "
        "  cran_urls <- c( "
        "    sprintf('https://cran.r-project.org/src/contrib/Archive/%s/%s_%s.tar.gz', pkg, pkg, ver), "
        "    sprintf('https://cran.r-project.org/src/contrib/%s_%s.tar.gz', pkg, ver) "
        "  ); "
        "  for (cu in cran_urls) { "
        "    ok <- tryCatch({ download.file(cu, tf, mode = 'wb', quiet = TRUE); file.exists(tf) && file.info(tf)$size > 100 }, error = function(e) FALSE); "
        "    if (isTRUE(ok)) { save_cache(tf, cpath_c); return(tf) } "
        "  }; "
        "  NULL "
        "}; "
    )


def validate_env_spec(
    env_data: dict[str, Any],
    *,
    allow_latest_snapshot: bool = False,
    ecosystem: str | None = None,
) -> tuple[str, dict[str, str]]:
    lang = str(env_data.get("language", "")).strip().lower()
    if lang not in ("python", "r"):
        raise ValueError(f"Unsupported sandbox language in env.yaml: {lang!r}")
    pkgs = env_data.get("packages") or {}
    if not isinstance(pkgs, dict) or len(pkgs) == 0:
        raise ValueError("env.yaml 'packages' must be a non-empty mapping of pinned package versions")
    if len(pkgs) > MAX_ENV_PACKAGES:
        raise ValueError(
            f"env.yaml declares {len(pkgs)} packages (maximum {MAX_ENV_PACKAGES} allowed for automated sandbox prep)"
        )
    bioc_rel = env_data.get("bioconductor_release")
    bioc_rel_s = str(bioc_rel).strip() if bioc_rel is not None else ""
    if str(ecosystem or "").strip().lower() == "bioconductor" and not bioc_rel_s:
        raise ValueError(
            "env.yaml must specify 'bioconductor_release' (e.g. '3.20' or '3.24') when target.ecosystem is 'bioconductor'"
        )
    if bioc_rel_s:
        if not SAFE_BIOC_RELEASE.match(bioc_rel_s):
            raise ValueError(f"Invalid bioconductor_release in env.yaml: {bioc_rel!r}")
    cran_snap = env_data.get("cran_snapshot")
    if cran_snap is not None and str(cran_snap).strip() != "":
        snap_val = str(cran_snap).strip()
        snap_re = SAFE_CRAN_SNAPSHOT if allow_latest_snapshot else SAFE_CRAN_SNAPSHOT_DATE
        if not snap_re.match(snap_val):
            expected = "YYYY-MM-DD or 'latest'" if allow_latest_snapshot else "YYYY-MM-DD"
            raise ValueError(f"Invalid cran_snapshot in env.yaml (expected {expected}): {cran_snap!r}")
    cleaned: dict[str, str] = {}
    for name, spec in pkgs.items():
        name_s = str(name).strip()
        spec_s = str(spec).strip()
        if not SAFE_PKG_NAME.match(name_s):
            raise ValueError(f"Rejected unsafe package name in env.yaml: {name_s!r}")
        if not spec_s or "*" in spec_s:
            raise ValueError(
                f"Wildcard or empty version spec disallowed for '{name_s}' in env.yaml ({spec_s!r}); pin an explicit version."
            )
        if lang == "python":
            if any(tok in spec_s for tok in ("http", "://", "@", "/", "\\", ";", "`", "$")):
                raise ValueError(f"Disallowed URL/shell token in Python specifier for {name_s}: {spec_s!r}")
            m_py = SAFE_PY_EXACT_PIN.match(spec_s)
            if not m_py:
                raise ValueError(
                    f"Python dependency '{name_s}' must use an exact version pin (e.g. '==1.2.3'), "
                    f"not open range/specifier {spec_s!r}"
                )
            cleaned[name_s] = f"=={m_py.group(1)}"
        else:
            if not SAFE_R_VER.match(spec_s):
                raise ValueError(f"Rejected unsafe or unpinned R version spec for {name_s}: {spec_s!r}")
            cleaned[name_s] = spec_s
    return lang, cleaned


def docker_image_digest(image: str) -> str:
    proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Docker image '{image}' not found locally. Build it first via runner/Dockerfile.*")
    return proc.stdout.strip()


def _build_stage_a_python_cmd(packages: dict[str, str]) -> str:
    """Build Stage A wheel install + site-disabled (-S -I) metadata pin check command.

    Never executes `/env/venv/bin/python` with site-packages enabled while network is on,
    preventing untrusted wheel `.pth` / `sitecustomize.py` startup hooks from running with network access.
    """
    req_specs = []
    exact_pins: dict[str, str] = {}
    for pkg, spec in sorted(packages.items()):
        ver = spec[2:] if spec.startswith("==") else spec
        req_specs.append(f"{pkg}=={ver}")
        exact_pins[pkg] = ver
    pin_check_py = (
        "import glob, importlib.metadata, json, re, sys; "
        f"req = json.loads({json.dumps(json.dumps(exact_pins))}); "
        "norm = lambda s: re.sub(r'[-_.]+', '-', s.strip().lower()); "
        "sp = glob.glob('/env/venv/lib/python*/site-packages') + glob.glob('/env/venv/lib64/python*/site-packages'); "
        "inst = {norm(d.metadata['Name']): d.version for d in importlib.metadata.distributions(path=sp) if d.metadata.get('Name')}; "
        "bad = [f'{p}: requested {v}, installed {inst.get(norm(p))}' for p, v in req.items() if inst.get(norm(p)) != v]; "
        "sys.exit('Python pin mismatch: ' + '; '.join(bad)) if bad else None"
    )
    return (
        "set -euo pipefail; "
        "uv venv /env/venv; "
        + (
            "uv pip install --python /env/venv/bin/python --only-binary=:all: "
            + " ".join(shlex.quote(s) for s in req_specs)
            if req_specs
            else "true"
        )
        + "; python3 -S -I -c " + shlex.quote(pin_check_py)
        + "; chmod -R a+rX /env"
    )


def _stage_a_ncpus() -> int:
    raw = str(os.environ.get("ERRATADB_STAGE_A_NCPUS", "1") or "1").strip()
    try:
        val = int(raw)
    except ValueError:
        val = 1
    return max(1, min(8, val))


def _build_stage_a_r_cmd(
    packages: dict[str, str],
    *,
    bioc_release: str | None = None,
    cran_snapshot: str = DEFAULT_P3M_CRAN_SNAPSHOT,
    exact_pin_packages: set[str] | frozenset[str] | None = None,
    allow_unpinned_all: bool = False,
) -> str:
    """Build Stage A R/Bioconductor install + pre-load `packageDescription()` pin check expression.

    When ``exact_pin_packages`` is None (default non-override runs), enforces exact version pin
    equality on ALL declared packages in ``env.yaml``. When ``exact_pin_packages`` is set
    (R override mode, e.g. testing a newer Bioconductor/CRAN release), enforces exact version
    pin equality ONLY on the specified target package(s) while still installing and verifying
    that companion packages (such as ``jsonlite`` or ``apeglm``) are installed.
    """
    snap = str(cran_snapshot or DEFAULT_P3M_CRAN_SNAPSHOT).strip()
    if not SAFE_CRAN_SNAPSHOT.match(snap):
        raise ValueError(f"Invalid cran_snapshot in Stage A R prep: {cran_snapshot!r}")
    bioc = str(bioc_release or "").strip() or None
    if bioc and not SAFE_BIOC_RELEASE.match(bioc):
        raise ValueError(f"Invalid bioconductor_release in Stage A R prep: {bioc_release!r}")

    if exact_pin_packages is None:
        strict_pkgs = set(packages.keys())
    else:
        exact_clean = [str(p).strip() for p in exact_pin_packages if str(p).strip()]
        if not exact_clean:
            if allow_unpinned_all:
                strict_pkgs = set()
            else:
                raise ValueError("exact_pin_packages cannot be empty")
        else:
            pkg_by_lower = {p.strip().lower(): p for p in packages}
            missing = sorted({p for p in exact_clean if p.lower() not in pkg_by_lower})
            if missing:
                raise ValueError(
                    f"exact_pin_packages {missing!r} not found in env.yaml packages {sorted(packages)!r}"
                )
            strict_pkgs = {pkg_by_lower[p.lower()] for p in exact_clean}

    # Check installed versions via packageDescription() BEFORE calling BiocManager::install(),
    # avoiding unnecessary downloads AND avoiding `.onLoad` execution during version checks.
    req_pairs = ", ".join(f'"{p}" = "{v}"' for p, v in sorted(packages.items()))
    exact_pins_r = ", ".join(f'"{p}"' for p in sorted(strict_pkgs))
    pin_check_parts: list[str] = []
    for p, v in sorted(packages.items()):
        check = (
            f'v_inst <- suppressWarnings(packageDescription("{p}", fields = "Version")); '
            f'if (is.na(v_inst) || !nzchar(as.character(v_inst))) stop("R package missing after Stage A: {p}")'
        )
        if p in strict_pkgs:
            check += (
                f'; if (as.character(v_inst) != "{v}") '
                f'stop(sprintf("R package version mismatch for %s: requested %s, installed %s", "{p}", "{v}", as.character(v_inst)))'
            )
        pin_check_parts.append(check)
    pin_checks = "; ".join(pin_check_parts)
    bioc_ver_arg = f', version = "{bioc}"' if bioc else ""
    bioc_str = bioc or ""
    ncpus = _stage_a_ncpus()
    return (
        "os_rel <- if (file.exists('/etc/os-release')) readLines('/etc/os-release', warn = FALSE) else character(0); "
        "cn <- sub('^VERSION_CODENAME=', '', grep('^VERSION_CODENAME=', os_rel, value = TRUE)[1]); "
        "cn <- gsub('[^a-z0-9]', '', tolower(cn)); "
        "if (is.na(cn) || !nzchar(cn)) cn <- 'noble'; "
        f'p3m_url <- sprintf("https://packagemanager.posit.co/cran/__linux__/%s/%s", cn, "{snap}"); '
        "repos_cur <- unlist(getOption('repos')); "
        "if (is.null(repos_cur) || length(repos_cur) == 0L) repos_cur <- character(); "
        "repos_cur['CRAN'] <- p3m_url; "
        "ua <- getOption('HTTPUserAgent'); "
        "if (is.null(ua) || !nzchar(as.character(ua)[1L])) { "
        "  options(HTTPUserAgent = sprintf('R/%s R (%s)', getRversion(), paste(getRversion(), R.version['platform'], R.version['arch'], R.version['os']))); "
        "}; "
        f"options(Ncpus = {ncpus}L, BIOCONDUCTOR_USE_CONTAINER_REPOSITORY = TRUE, download.file.method = 'libcurl', repos = repos_cur); "
        "dir.create('/env/rlib', showWarnings = FALSE, recursive = TRUE); "
        ".libPaths(c('/env/rlib', .libPaths())); "
        f"req_vers <- c({req_pairs}); "
        f"exact_pins <- c({exact_pins_r}); "
        "need <- character(0); "
        "for (p in names(req_vers)) { "
        "  v_cur <- suppressWarnings(packageDescription(p, fields = 'Version')); "
        "  if (is.na(v_cur) || !nzchar(as.character(v_cur)) || (p %in% exact_pins && as.character(v_cur) != req_vers[[p]])) { "
        "    need <- c(need, p); "
        "  } "
        "}; "
        "if (length(need) > 0) { "
        f'  bioc_ver <- if (nzchar("{bioc_str}")) "{bioc_str}" else as.character(BiocManager::version()); '
        "  site_repo <- character(); "
        "  bioc_bin <- tryCatch(BiocManager::containerRepository(version = bioc_ver), error = function(e) character()); "
        "  if (length(bioc_bin) == 0L) { "
        "    p3m_bioc <- sprintf('https://packagemanager.posit.co/bioconductor/__linux__/%s/packages/%s/bioc', cn, bioc_ver); "
        "    con <- url(paste0(p3m_bioc, '/src/contrib/PACKAGES')); "
        "    p3m_ok <- tryCatch({ suppressWarnings(open(con, 'rb')); close(con); TRUE }, error = function(e) { try(close(con), silent = TRUE); FALSE }); "
        "    if (isTRUE(p3m_ok)) site_repo <- p3m_bioc; "
        "  }; "
        f"  tryCatch(BiocManager::install(need, lib = '/env/rlib', site_repository = site_repo, update = FALSE, ask = FALSE, force = TRUE, Ncpus = {ncpus}L{bioc_ver_arg}), error = function(e) {{ message('BiocManager::install fallback: ', conditionMessage(e)) }}); "
        "  still_missing_comp <- setdiff(need[vapply(need, function(p) { v <- suppressWarnings(packageDescription(p, fields = 'Version')); is.na(v) || !nzchar(as.character(v)) }, logical(1))], exact_pins); "
        "  if (length(still_missing_comp) > 0L) { "
        "    native_bioc <- as.character(BiocManager::version()); "
        "    native_repo <- tryCatch(BiocManager::containerRepository(version = native_bioc), error = function(e) character()); "
        f"    tryCatch(BiocManager::install(still_missing_comp, lib = '/env/rlib', site_repository = native_repo, update = FALSE, ask = FALSE, force = TRUE, Ncpus = {ncpus}L), error = function(e) {{ message('Native Bioc companion fallback: ', conditionMessage(e)) }}); "
        "  }; "
        + _r_cached_tarball_helper()
        + "  for (p in exact_pins) { "
        "    v_chk <- suppressWarnings(packageDescription(p, fields = 'Version')); "
        "    if (is.na(v_chk) || as.character(v_chk) != req_vers[[p]]) { "
        "      tf <- erratadb_fetch_tarball(p, req_vers[[p]], bioc_ver); "
        "      if (!is.null(tf) && file.exists(tf)) { "
        "        td <- tempfile(); dir.create(td); try(untar(tf, exdir = td), silent = TRUE); "
        "        dcf_p <- file.path(td, p, 'DESCRIPTION'); "
        "        if (file.exists(dcf_p)) { "
        "          dcf <- tryCatch(read.dcf(dcf_p, fields = c('Depends', 'Imports', 'LinkingTo')), error = function(e) NULL); "
        "          if (!is.null(dcf)) { "
        "            raw_d <- paste(na.omit(as.character(dcf)), collapse = ','); "
        "            deps <- unique(trimws(sub('\\\\s*\\\\(.*$', '', unlist(strsplit(raw_d, ','))))); "
        "            deps <- setdiff(deps[nzchar(deps)], c('R', rownames(installed.packages()))); "
        f"            if (length(deps) > 0L) tryCatch(BiocManager::install(deps, lib = '/env/rlib', update = FALSE, ask = FALSE, Ncpus = {ncpus}L), error = function(e) tryCatch(install.packages(deps, lib = '/env/rlib', Ncpus = {ncpus}L), error = function(e2) NULL)); "
        "          } "
        "        }; "
        f"        tryCatch(install.packages(tf, repos = NULL, type = 'source', lib = '/env/rlib', Ncpus = {ncpus}L), error = function(e) NULL); "
        "      } "
        "    } "
        "  }; "
        "}; "
        + pin_checks
    )


@contextmanager
def _cache_dir_lock(lock_name: str):
    """Advisory POSIX file lock preventing concurrent Stage A cache races on shared env/batch hashes."""
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    lock_path = CACHE_ROOT / f".{lock_name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def ensure_env_prepared(
    *,
    lang: str,
    packages: dict[str, str],
    env_data: dict[str, Any],
    image: str,
    image_digest: str,
    rebuild_env: bool = False,
    exact_pin_packages: set[str] | frozenset[str] | None = None,
) -> Path:
    """Stage A: Install pinned registry dependencies into a cached host directory (NO user code)."""
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    bioc_release = str(env_data.get("bioconductor_release") or "").strip() or None
    cran_snapshot = str(env_data.get("cran_snapshot") or DEFAULT_P3M_CRAN_SNAPSHOT).strip()
    hash_payload: dict[str, Any] = {
        "lang": lang,
        "packages": packages,
        "bioc": bioc_release,
        "cran_snapshot": cran_snapshot if lang == "r" else None,
        "image_digest": image_digest,
    }
    if lang == "r" and exact_pin_packages is not None:
        hash_payload["exact_pin_packages"] = sorted(exact_pin_packages)
    env_hash = sha256_canonical_json(hash_payload)[:16]
    env_dir = CACHE_ROOT / f"{lang}-{env_hash}"
    ready_marker = env_dir / ".ready"

    if ready_marker.exists() and not rebuild_env:
        return env_dir

    with _cache_dir_lock(env_dir.name):
        if ready_marker.exists() and not rebuild_env:
            return env_dir

        if env_dir.exists():
            shutil.rmtree(env_dir)
        env_dir.mkdir(parents=True, exist_ok=True)

        if lang == "python":
            cmd_inner = _build_stage_a_python_cmd(packages)
            prep_cmd = [
                "docker", "run", "--rm",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--memory=4g", "--cpus=2",
                "-e", "HOME=/tmp",
                "-e", "UV_CACHE_DIR=/tmp/uv-cache",
                "-v", f"{env_dir}:/env:rw",
                image,
                "bash", "-lc", cmd_inner,
            ]
        else:
            r_install = _build_stage_a_r_cmd(
                packages,
                bioc_release=bioc_release,
                cran_snapshot=cran_snapshot,
                exact_pin_packages=exact_pin_packages,
            )
            prep_script = (
                "set -e\n"
                "Rscript - <<'__ERRATADB_STAGE_A_EOF__'\n"
                f"{r_install}\n"
                "__ERRATADB_STAGE_A_EOF__\n"
                "chmod -R a+rX /env"
            )
            prep_cmd = [
                "docker", "run", "--rm",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--memory=4g", "--cpus=2",
                "-e", "HOME=/tmp",
                "-e", "TMPDIR=/tmp",
                "-e", "BIOCONDUCTOR_USE_CONTAINER_REPOSITORY=TRUE",
                "-v", f"{env_dir}:/env:rw",
                *_stage_a_cache_docker_args(),
                image,
                "bash", "-lc", prep_script,
            ]

        print(f"[Stage A] Preparing {lang} sandbox env ({env_dir.name})...", file=sys.stderr)
        try:
            proc = subprocess.run(prep_cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired as exc:
            raise StageAInstallError(f"Stage A environment prep timed out after 600s for {env_dir.name}") from exc
        if proc.returncode != 0:
            raise StageAInstallError(
                f"Stage A environment prep failed (exit {proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout[-2000:]}\nSTDERR:\n{proc.stderr[-2000:]}"
            )

        ready_marker.write_text(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n", encoding="utf-8")
    return env_dir


def run_isolated_stage_b(
    *,
    lang: str,
    staged_dir: Path,
    script_file: str,
    env_dir: Path,
    image: str,
    sandbox_cfg: dict[str, Any],
) -> tuple[int, int, bool, str, str]:
    """Stage B: Execute MRE inside a locked-down, --network=none, read-only Docker container."""
    timeout_s = int(sandbox_cfg.get("timeout_seconds", 120))
    memory = str(sandbox_cfg.get("memory_limit", "4g"))
    cpus = str(sandbox_cfg.get("cpus", 2))
    pids = str(sandbox_cfg.get("pids_limit", 128))
    tmpfs_size = str(sandbox_cfg.get("tmpfs_size", "512m"))

    quoted_script = shlex.quote(f"/workspace/{script_file}")
    wrapper_nonce = uuid.uuid4().hex
    wrapper_sentinel = f"---ERRATADB_WRAPPER_SENTINEL:{wrapper_nonce}---"
    if lang == "python":
        wrapper = (
            "set +e; "
            f"/env/venv/bin/python {quoted_script}; "
            "RC=$?; "
            f"echo '{wrapper_sentinel}'; "
            f"if [ -f /tmp/work/result.json ]; then echo '{RESULT_BEGIN}'; cat /tmp/work/result.json; echo ''; echo '{RESULT_END}'; fi; "
            f"echo '{RUNTIME_BEGIN}'; /env/venv/bin/python -S -I --version 2>&1; echo '{RUNTIME_END}'; "
            f"echo '{PKGS_BEGIN}'; "
            "python3 -S -I -c 'import glob, importlib.metadata, json; sp = glob.glob(\"/env/venv/lib/python*/site-packages\") + glob.glob(\"/env/venv/lib64/python*/site-packages\"); print(json.dumps({d.metadata[\"Name\"]: d.version for d in importlib.metadata.distributions(path=sp) if d.metadata.get(\"Name\")}, sort_keys=True))'; "
            f"echo '{PKGS_END}'; "
            "exit $RC"
        )
    else:
        wrapper = (
            "set +e; "
            f"Rscript {quoted_script}; "
            "RC=$?; "
            f"echo '{wrapper_sentinel}'; "
            f"if [ -f /tmp/work/result.json ]; then echo '{RESULT_BEGIN}'; cat /tmp/work/result.json; echo ''; echo '{RESULT_END}'; fi; "
            f"echo '{RUNTIME_BEGIN}'; Rscript -e 'cat(R.version.string, \"\\n\")'; echo '{RUNTIME_END}'; "
            f"echo '{PKGS_BEGIN}'; "
            "Rscript -e 'suppressPackageStartupMessages(library(jsonlite)); ip <- installed.packages(); v <- setNames(as.list(ip[, \"Version\"]), ip[, \"Package\"]); cat(toJSON(v, auto_unbox=TRUE), \"\\n\")'; "
            f"echo '{PKGS_END}'; "
            "exit $RC"
        )

    cname = f"erratadb-sb-{uuid.uuid4().hex[:12]}"
    docker_cmd = [
        "docker", "run", "--rm",
        "--name", cname,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        f"--pids-limit={pids}",
        f"--memory={memory}",
        f"--cpus={cpus}",
        "--user", "65534:65534",
        "--tmpfs", f"/tmp/work:rw,nosuid,size={tmpfs_size},mode=1777",
        "--tmpfs", "/tmp:rw,nosuid,size=256m,mode=1777",
        "-e", "HOME=/tmp/work",
        "-e", "TMPDIR=/tmp/work",
        "-e", "ERRATADB_SANDBOX=1",
        "-e", "R_LIBS_USER=/env/rlib",
        "-e", "OPENBLAS_NUM_THREADS=2",
        "-e", "OMP_NUM_THREADS=2",
        "-v", f"{env_dir.resolve()}:/env:ro",
        "-v", f"{staged_dir.resolve()}:/workspace:ro",
        "-w", "/tmp/work",
        image,
        "bash", "-c", wrapper,
    ]

    def _drain_capped(stream: Any, out_chunks: list[bytes]) -> None:
        total = 0
        truncated = False
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if total < MAX_CAPTURE_BYTES:
                    keep = chunk[: MAX_CAPTURE_BYTES - total]
                    out_chunks.append(keep)
                    total += len(keep)
                else:
                    truncated = True
        finally:
            if truncated:
                out_chunks.append(b"\n[runner: output truncated at 2 MiB cap]\n")

    t0 = time.monotonic()
    timed_out = False
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    proc = subprocess.Popen(docker_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    t_out = threading.Thread(target=_drain_capped, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_capped, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        rc = 124
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, check=False)
        proc.kill()
        proc.wait(timeout=10)
    finally:
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return rc, elapsed_ms, timed_out, stdout, stderr


def maybe_sign_report(report: dict[str, Any]) -> dict[str, Any]:
    """Attach canonical SHA-256 and Ed25519 signature when signing key is configured."""
    body = {k: v for k, v in report.items() if k != "integrity"}
    digest_hex = sha256_canonical_json(body)
    runner_identity = os.environ.get("GITHUB_WORKFLOW_REF") or (
        "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local-runner"
    )
    git_commit_sha = os.environ.get("GITHUB_SHA", "").strip()

    key_pem: bytes | None = None
    key_path = os.environ.get("ERRATADB_SIGNING_KEY_PATH")
    if key_path and Path(key_path).is_file():
        key_pem = Path(key_path).read_bytes()
    elif os.environ.get("ERRATADB_SIGNING_PRIVATE_KEY"):
        key_pem = os.environ["ERRATADB_SIGNING_PRIVATE_KEY"].encode("utf-8")

    key_id = os.environ.get("ERRATADB_SIGNING_KEY_ID", "erratadb-ci-ed25519-2026")
    if key_pem:
        try:
            signed = sign_verification_report(
                body,
                private_key_pem=key_pem,
                public_key_id=key_id,
                runner_identity=runner_identity,
                git_commit_sha=git_commit_sha,
            )
            return signed
        except Exception as exc:
            print(f"WARNING: Ed25519 signing failed ({exc}); falling back to unsigned.", file=sys.stderr)

    integrity: dict[str, Any] = {
        "report_sha256": digest_hex,
        "signature_status": "ci_attested" if os.environ.get("GITHUB_ACTIONS") == "true" else "unsigned_local",
        "runner_identity": runner_identity,
    }
    if git_commit_sha and re.match(r"^[a-f0-9]{7,40}$", git_commit_sha):
        integrity["git_commit_sha"] = git_commit_sha
    out = dict(body)
    out["integrity"] = integrity
    return out


def maybe_sign_digest(digest_hex: str) -> dict[str, Any]:
    """Legacy helper retained for compatibility; prefer `maybe_sign_report`."""
    runner_identity = os.environ.get("GITHUB_WORKFLOW_REF") or (
        "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local-runner"
    )
    return {
        "report_sha256": digest_hex,
        "signature_status": "ci_attested" if os.environ.get("GITHUB_ACTIONS") == "true" else "unsigned_local",
        "runner_identity": runner_identity,
    }


def _match_target_package(target_pkg: str, all_pkgs: dict[str, str]) -> tuple[bool, str | None]:
    target_l = target_pkg.strip().lower()
    # Pass 1: exact case-insensitive match
    for k, v in all_pkgs.items():
        if k.strip().lower() == target_l:
            return True, str(v)
    # Pass 2: PEP 503 separator-normalized match (reject ambiguous multi-matches)
    norm_target = re.sub(r"[-_.]+", "-", target_l)
    matches = [(k, str(v)) for k, v in all_pkgs.items() if re.sub(r"[-_.]+", "-", k.strip().lower()) == norm_target]
    if len(matches) == 1:
        return True, matches[0][1]
    return False, None


def _values_genuinely_different(expected: Any, actual: Any) -> bool:
    """Return True if expected_value and actual_value represent genuinely different outcomes."""
    if (
        isinstance(expected, int)
        and not isinstance(expected, bool)
        and isinstance(actual, int)
        and not isinstance(actual, bool)
    ):
        return expected != actual
    if (
        isinstance(expected, (int, float))
        and not isinstance(expected, bool)
        and isinstance(actual, (int, float))
        and not isinstance(actual, bool)
    ):
        exp_nan = math.isnan(float(expected))
        act_nan = math.isnan(float(actual))
        if exp_nan and act_nan:
            return False
        if exp_nan != act_nan:
            return True
        return float(expected) != float(actual)
    return expected != actual


_CRASH_WORD = r"(?:errors?|exceptions?|tracebacks?|crash(?:es|ed)?|fatal(?:\s+errors?)?|segfaults?)"
_NEGATED_CRASH_RE = re.compile(
    rf"\b(?:no|not|without|zero|0)\s+(?:any\s+)?{_CRASH_WORD}(?:\s*(?:,|/|or|nor|and)\s*{_CRASH_WORD})*\b",
    re.I,
)
_NON_CRASH_LITERALS = {"", "none", "null", "false", "no", "ok", "n/a", "0"}


def _details_indicate_crash(details: dict[str, Any]) -> bool:
    for key in ("error", "exception", "crash", "traceback"):
        val = details.get(key)
        if val is True:
            return True
        if isinstance(val, str):
            stripped = val.strip()
            cleaned = _NEGATED_CRASH_RE.sub("", stripped).strip()
            if cleaned and cleaned.lower() not in _NON_CRASH_LITERALS:
                return True
    for val in details.values():
        if isinstance(val, str):
            cleaned = _NEGATED_CRASH_RE.sub("", val)
            if re.search(r"\b(error|exception|traceback|crash|fatal|segfault)\b", cleaned, re.I):
                return True
    return False


def evaluate_reproduction_honesty(
    entry: dict[str, Any],
    parsed_result: dict[str, Any],
    *,
    rc: int,
    timed_out: bool,
    target_pkg_verified: bool,
) -> tuple[bool, str | None]:
    """Determine whether Stage B reproduction passed, blocking trivial no-op or measurement-less MREs."""
    if not (
        rc == 0
        and not timed_out
        and target_pkg_verified
        and parsed_result.get("reproduced") is True
    ):
        return False, None

    sev_level = str((entry.get("severity") or {}).get("level") or "").strip().lower()
    failure_mode = str(entry.get("failure_mode") or "").strip().lower()
    is_crash_advisory = (sev_level == "low") or (failure_mode == "crash_or_hang")
    details = parsed_result.get("details") if isinstance(parsed_result.get("details"), dict) else {}
    crash_captured = is_crash_advisory and _details_indicate_crash(details)

    expected_val = parsed_result.get("expected_value")
    actual_val = parsed_result.get("actual_value")
    if expected_val is None or actual_val is None:
        if not crash_captured:
            return (
                False,
                "[runner] Rejected MRE with missing measurements: both expected_value and actual_value "
                f"are required for non-crash advisories (expected_value={expected_val!r}, "
                f"actual_value={actual_val!r}).",
            )
        return True, None

    if not _values_genuinely_different(expected_val, actual_val):
        if not crash_captured:
            return (
                False,
                "[runner] Rejected no-op MRE: expected_value and actual_value are identical "
                f"({expected_val!r} == {actual_val!r}).",
            )
    return True, None


def _resolve_target_package_key(target_package: str, packages: dict[str, str], lang: str) -> str | None:
    """Resolve `target_package` to its key in `packages` (exact case-insensitive first, then normalized)."""
    target_s = str(target_package or "").strip()
    if not target_s:
        return None
    for k in packages:
        if k.strip().lower() == target_s.lower():
            return k
    norm_fn = (
        (lambda s: re.sub(r"[-_.]+", "-", s.strip().lower()))
        if lang == "python"
        else (lambda s: re.sub(r"[-_]+", "", s.strip().lower()))
    )
    norm_target = norm_fn(target_s)
    norm_matches = [k for k in packages if norm_fn(k) == norm_target]
    if len(norm_matches) > 1:
        raise ValueError(
            f"Ambiguous package match for target {target_s!r} in env.yaml: {norm_matches}"
        )
    return norm_matches[0] if len(norm_matches) == 1 else None


def rewrite_env_target_version(
    env_data: dict[str, Any],
    target_package: str,
    override_version: str,
    *,
    override_bioc_release: str | None = None,
    override_cran_snapshot: str | None = None,
) -> dict[str, Any]:
    """Return a copy of env_data with ONLY the target package version pin rewritten.

    Preserves PyPI `==<ver>` vs R `<ver>` formatting and never mutates the caller's dict.
    When `override_bioc_release` is set and `override_cran_snapshot` is not explicitly provided,
    sets `cran_snapshot` to `"latest"` so newer Bioconductor/R releases do not inherit the stale
    default `2025-04-01` R 4.4 P3M CRAN snapshot.
    """
    if not isinstance(env_data, dict):
        raise ValueError("env.yaml data must be a mapping")
    lang, _ = validate_env_spec(env_data)
    ver_s = str(override_version or "").strip()
    if not ver_s or "*" in ver_s:
        raise ValueError(f"Unsafe or empty --override-target-version: {override_version!r}")
    if any(tok in ver_s for tok in ("http", "://", "@", "/", "\\", ";", "`", "$", "\n", "\r")):
        raise ValueError(f"Disallowed token in --override-target-version: {override_version!r}")

    if lang == "python":
        m_py = SAFE_PY_EXACT_PIN.match(ver_s)
        if not m_py:
            raise ValueError(
                f"Invalid Python override version {override_version!r}; expected exact pin like '0.7.1' or '==0.7.1'"
            )
        normalized_ver = f"=={m_py.group(1)}"
    else:
        if not SAFE_R_VER.match(ver_s):
            raise ValueError(f"Invalid R override version {override_version!r}; expected numeric R version like '1.54.1'")
        normalized_ver = ver_s

    target_s = str(target_package or "").strip()
    if not target_s or not SAFE_PKG_NAME.match(target_s):
        raise ValueError(f"Invalid target package name: {target_package!r}")

    new_env: dict[str, Any] = dict(env_data)
    orig_pkgs = env_data.get("packages") or {}
    new_pkgs: dict[str, str] = {str(k): str(v) for k, v in orig_pkgs.items()}

    matched_key = _resolve_target_package_key(target_s, new_pkgs, lang)
    if matched_key is not None:
        new_pkgs[matched_key] = normalized_ver
    else:
        new_pkgs[target_s] = normalized_ver
    new_env["packages"] = new_pkgs

    bioc_overridden = False
    if override_bioc_release is not None and str(override_bioc_release).strip() != "":
        bioc_s = str(override_bioc_release).strip()
        if not SAFE_BIOC_RELEASE.match(bioc_s):
            raise ValueError(f"Invalid --override-bioc-release: {override_bioc_release!r}")
        new_env["bioconductor_release"] = bioc_s
        bioc_overridden = True

    if override_cran_snapshot is not None and str(override_cran_snapshot).strip() != "":
        snap_s = str(override_cran_snapshot).strip()
        if not SAFE_CRAN_SNAPSHOT.match(snap_s):
            raise ValueError(
                f"Invalid --override-cran-snapshot (expected YYYY-MM-DD or 'latest'): {override_cran_snapshot!r}"
            )
        new_env["cran_snapshot"] = snap_s
    elif bioc_overridden:
        new_env["cran_snapshot"] = "latest"

    # Validate final rewritten env spec strictly before returning
    validate_env_spec(new_env, allow_latest_snapshot=True)
    return new_env


def _has_api_incompat_error(*texts: str) -> bool:
    for txt in texts:
        if txt and _API_INCOMPAT_RE.search(txt):
            return True
    return False


def _details_api_incompat_strings(details: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for k, v in details.items():
        if isinstance(v, str) and any(
            tok in str(k).lower() for tok in ("err", "exc", "crash", "msg", "message", "trace", "fail")
        ):
            out.append(v)
    return out


def _discrepancy_absent_for_non_crash(repro: dict[str, Any]) -> bool:
    """Verify expected_value / actual_value confirm discrepancy is absent on a non-crash `reproduced=False` run."""
    if "expected_value" not in repro or "actual_value" not in repro:
        return False
    exp = repro.get("expected_value")
    act = repro.get("actual_value")
    max_diff = repro.get("max_abs_diff")
    has_zero_diff = (
        isinstance(max_diff, (int, float))
        and not isinstance(max_diff, bool)
        and not math.isnan(float(max_diff))
        and float(max_diff) == 0.0
    )

    if exp is None and act is None:
        # Both null/NaN only proves fixed when max_abs_diff explicitly records 0 discrepancy (e.g. NaN p-value fix)
        return has_zero_diff
    if exp is None or act is None:
        return False

    if (
        isinstance(exp, (int, float))
        and not isinstance(exp, bool)
        and isinstance(act, (int, float))
        and not isinstance(act, bool)
    ):
        exp_f = float(exp)
        act_f = float(act)
        if math.isnan(exp_f) and math.isnan(act_f):
            return has_zero_diff
        if not (math.isfinite(exp_f) and math.isfinite(act_f)):
            return False
        if exp_f == act_f:
            return True
        # Reject opposite-sign divergence on non-trivial magnitudes unconditionally
        if abs(exp_f) > 1e-6 and abs(act_f) > 1e-6 and (exp_f > 0) != (act_f > 0):
            return False
        if has_zero_diff and exp_f > 0 and 0 <= act_f <= exp_f:
            # Upper-threshold bound metrics (e.g. max_adjusted_count <= INT_MAX with max_abs_diff == 0)
            return True
        abs_diff = abs(exp_f - act_f)
        scale = max(abs(exp_f), abs(act_f))
        if exp_f == 0.0:
            return abs_diff <= 1e-6
        tol = max(1e-3, 0.02 * scale)
        return abs_diff <= tol

    if type(exp) is not type(act):
        return False
    return exp == act


def classify_version_run(run_result: dict[str, Any], entry: dict[str, Any]) -> str:
    """Deterministically map a multi-version sandbox run result to one of 4 statuses.

    Returns one of:
      - ``reproduced``: exit 0, target package verified, reproduced == True, passes evaluate_reproduction_honesty().
      - ``not_reproduced``: exit 0, target package verified, reproduced == False, no API errors, and for
        non-crash bugs expected_value / actual_value confirm discrepancy is absent / fixed.
      - ``api_incompatible``: Stage A installed the package, but Stage B exited non-zero on a non-crash bug,
        threw Python/R API/signature/import errors, timed out, or failed to emit valid measurements
        (never falsely marked ``not_reproduced`` / safe).
      - ``install_unavailable``: Stage A failed to resolve/install a prebuilt binary for that version
        under the current runtime (never falsely marked safe).
    """
    if not isinstance(run_result, dict):
        return "api_incompatible"

    stage_a_status = str(run_result.get("stage_a_status") or "").strip().lower()
    sandbox_status = str(run_result.get("sandbox_execution_status") or "").strip().lower()
    if (
        stage_a_status == "failed"
        or run_result.get("stage_a_failed") is True
        or bool(run_result.get("stage_a_error"))
        or sandbox_status == "install_unavailable"
    ):
        return "install_unavailable"

    repro = run_result.get("repro_execution")
    if not isinstance(repro, dict):
        repro = {}

    target_pkg_verified = run_result.get("target_package_verified")
    if target_pkg_verified is not True:
        return "install_unavailable"

    # When an explicit override_target_version was requested, confirm observed version matches
    req_override = run_result.get("override_target_version")
    obs_ver = run_result.get("observed_target_version")
    if req_override is not None and str(req_override).strip():
        req_clean = str(req_override).strip()
        if req_clean.startswith("=="):
            req_clean = req_clean[2:].strip()
        obs_clean = str(obs_ver or "").strip()
        if not obs_clean or obs_clean != req_clean:
            return "install_unavailable"

    rc = repro.get("exit_code")
    timed_out = bool(repro.get("timed_out", False)) or (sandbox_status == "timed_out")
    stdout_excerpt = str(repro.get("stdout_excerpt") or "")
    stderr_excerpt = str(repro.get("stderr_excerpt") or "")
    details = repro.get("details") if isinstance(repro.get("details"), dict) else {}

    sev_level = str((entry.get("severity") or {}).get("level") or "").strip().lower()
    failure_mode = str(entry.get("failure_mode") or "").strip().lower()
    is_crash_advisory = (sev_level == "low") or (failure_mode == "crash_or_hang")

    # 1. Valid reproduction check (strictly gated by evaluate_reproduction_honesty)
    if rc == 0 and not timed_out and repro.get("reproduced") is True:
        honest, _reason = evaluate_reproduction_honesty(
            entry,
            repro,
            rc=0,
            timed_out=False,
            target_pkg_verified=True,
        )
        if honest:
            return "reproduced"
        # Failed honesty check (e.g. no-op / missing measurements) -> never mark reproduced or safe
        return "api_incompatible"

    # 2. Timeout or non-zero exit -> NEVER falsely marked not_reproduced / safe
    if timed_out or rc != 0:
        return "api_incompatible"

    # 3. Exit 0 with API incompatibility error, runner rejection, missing result block, or non-bool reproduced
    if _has_api_incompat_error(stderr_excerpt, *_details_api_incompat_strings(details)):
        return "api_incompatible"
    if (
        "[runner] Rejected" in stderr_excerpt
        or "[runner] JSON decode error" in stderr_excerpt
        or "[runner] Missing result JSON block" in stderr_excerpt
    ):
        return "api_incompatible"
    if repro.get("reproduced") is not False:
        return "api_incompatible"
    # Guard against stdout-only tracebacks when stderr was empty or merged
    if _has_api_incompat_error(stdout_excerpt.split(RESULT_BEGIN)[0]):
        return "api_incompatible"

    # Require actual MRE evidence (prevent empty/missing result blocks from classifying as clean)
    has_any_result_evidence = bool(
        str(repro.get("metric_name") or "").strip()
        or details
        or repro.get("expected_value") is not None
        or repro.get("actual_value") is not None
    )
    if not has_any_result_evidence:
        return "api_incompatible"

    # 4. Exit 0, target package verified, reproduced == False, no API errors
    if is_crash_advisory:
        if _details_indicate_crash(details):
            return "api_incompatible"
        return "not_reproduced"

    if _discrepancy_absent_for_non_crash(repro):
        return "not_reproduced"

    # Fail closed if measurements are missing or still show an unresolved discrepancy
    return "api_incompatible"


def _execute_entry_core(
    entry_dir: Path,
    *,
    update_entry: bool = False,
    rebuild_env: bool = False,
    write_verification_file: bool = True,
    catch_stage_a_error: bool = False,
    exact_pin_packages: set[str] | frozenset[str] | None = None,
    allow_latest_snapshot: bool = False,
) -> dict[str, Any]:
    cfg = load_config()
    sandbox_cfg = cfg["sandbox"]

    entry_yaml_path = safe_entry_file(entry_dir, "entry.yaml", "entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    repro_cfg = entry["reproduction"]
    script_file = repro_cfg["script_file"]
    env_file = repro_cfg["env_file"]
    env_path = safe_entry_file(entry_dir, env_file, "reproduction.env_file")
    script_path = safe_entry_file(entry_dir, script_file, "reproduction.script_file")
    report_file = entry.get("verification", {}).get("report_file", "verification.json")
    verif_path = safe_entry_file(entry_dir, report_file, "verification.report_file")

    patch_file = repro_cfg.get("patch_file")
    patch_path: Path | None = None
    if patch_file:
        patch_path = safe_entry_file(entry_dir, patch_file, "reproduction.patch_file")
        if not patch_path.is_file():
            raise FileNotFoundError(f"Declared reproduction.patch_file not found: {patch_path}")

    env_data = yaml.safe_load(env_path.read_text(encoding="utf-8"))
    target_eco_decl = str((entry.get("target") or {}).get("ecosystem", "")).strip().lower() or None
    lang, packages = validate_env_spec(
        env_data,
        allow_latest_snapshot=allow_latest_snapshot,
        ecosystem=target_eco_decl,
    )
    entry_lang = str(repro_cfg.get("language", "")).strip().lower()
    if entry_lang != lang:
        raise ValueError(
            f"Language mismatch between entry.yaml ({entry_lang!r}) and {env_file} ({lang!r})"
        )

    # Static safety + target-import scan on EVERY executable manifest file before staging or mounting
    target_pkg_decl = str((entry.get("target") or {}).get("package", "")).strip()
    exec_files: list[tuple[str, Path]] = [(script_file, script_path)]
    if patch_path is not None and patch_file is not None:
        exec_files.append((patch_file, patch_path))
    for fname, fpath in exec_files:
        src_text = fpath.read_text(encoding="utf-8")
        safety_issues = scan_source_by_lang(src_text, fname, lang)
        if fname == script_file and target_pkg_decl:
            safety_issues.extend(check_target_package_referenced(src_text, target_pkg_decl, lang, fname))
        if safety_issues:
            raise ValueError(f"Static safety scan failed for {fname}:\n" + "\n".join(safety_issues))

    if lang == "python":
        image = os.environ.get("ERRATADB_PY_IMAGE", "").strip() or sandbox_cfg["py_image"]
        img_digest = docker_image_digest(image)
    else:
        image, img_digest = resolve_r_sandbox_image(
            str(env_data.get("bioconductor_release") or "").strip() or None,
            sandbox_cfg["r_image"],
        )

    try:
        prep_kwargs: dict[str, Any] = {}
        if exact_pin_packages is not None:
            prep_kwargs["exact_pin_packages"] = exact_pin_packages
        env_dir = ensure_env_prepared(
            lang=lang,
            packages=packages,
            env_data=env_data,
            image=image,
            image_digest=img_digest,
            rebuild_env=rebuild_env,
            **prep_kwargs,
        )
    except StageAInstallError as exc:
        if not catch_stage_a_error:
            raise
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        runner_identity = os.environ.get("GITHUB_WORKFLOW_REF") or (
            "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local-runner"
        )
        err_msg = str(exc)[-2000:]
        return {
            "schema_version": "1.0",
            "entry_id": entry["id"],
            "executed_at": now_iso,
            "execution_mode": "docker_isolated",
            "network_disabled": True,
            "dependency_prep_network": True,
            "mre_execution_network": False,
            "container_image": image,
            "container_image_digest": img_digest,
            "runner_identity": runner_identity,
            "stage_a_status": "failed",
            "stage_a_error": err_msg,
            "target_package_verified": False,
            "observed_target_version": None,
            "sandbox_execution_status": "install_unavailable",
            "installed_packages": {},
            "runtime_info": "",
            "repro_execution": {
                "exit_code": None,
                "runtime_ms": 0,
                "timed_out": False,
                "reproduced": False,
                "metric_name": "",
                "expected_value": None,
                "actual_value": None,
                "max_abs_diff": None,
                "discrepancy_resolved": None,
                "workaround_value": None,
                "details": {},
                "stdout_excerpt": "",
                "stderr_excerpt": err_msg,
            },
            "badge": "unreproducible",
        }

    # Stage ONLY declared manifest files plus immutable canonical scientific spec (never raw mutable entry.yaml)
    entry_spec_for_digest = {
        k: v for k, v in entry.items()
        if k not in ("verification", "maintainer_status", "references")
    }
    entry_scientific_bytes = json.dumps(
        entry_spec_for_digest, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")

    manifest_sources: dict[str, Path] = {
        env_file: env_path,
        script_file: script_path,
    }
    if patch_file and patch_path is not None:
        manifest_sources[patch_file] = patch_path

    with tempfile.TemporaryDirectory(prefix="erratadb-stage-") as stage_tmp:
        staged_dir = Path(stage_tmp)
        os.chmod(staged_dir, 0o755)
        manifest_digests: dict[str, str] = {}
        sci_dst = staged_dir / "entry.scientific.json"
        sci_dst.write_bytes(entry_scientific_bytes)
        os.chmod(sci_dst, 0o444)
        manifest_digests["entry.scientific.json"] = hashlib.sha256(entry_scientific_bytes).hexdigest()
        for rel_name, src_path in sorted(manifest_sources.items()):
            raw_bytes = src_path.read_bytes()
            dst_path = staged_dir / rel_name
            dst_path.write_bytes(raw_bytes)
            os.chmod(dst_path, 0o444)
            manifest_digests[rel_name] = hashlib.sha256(raw_bytes).hexdigest()
        os.chmod(staged_dir, 0o555)

        print(f"[Stage B] Running {entry['id']} ({script_file}) in --network=none sandbox...", file=sys.stderr)
        rc, elapsed_ms, timed_out, stdout, stderr = run_isolated_stage_b(
            lang=lang,
            staged_dir=staged_dir,
            script_file=script_file,
            env_dir=env_dir,
            image=image,
            sandbox_cfg=sandbox_cfg,
        )

        # If a standalone executable patch_file exists, run it in a genuine second sandbox process
        standalone_wk_res: dict[str, Any] | None = None
        if patch_file and patch_path is not None and patch_file.lower().endswith((".r", ".py")):
            print(f"[Stage B-2] Running standalone workaround {patch_file} in isolated sandbox...", file=sys.stderr)
            wk_rc, wk_ms, wk_to, wk_out, wk_err = run_isolated_stage_b(
                lang=lang,
                staged_dir=staged_dir,
                script_file=patch_file,
                env_dir=env_dir,
                image=image,
                sandbox_cfg=sandbox_cfg,
            )
            wk_sentinel_m = re.search(r"---ERRATADB_WRAPPER_SENTINEL:[0-9a-f]{32}---", wk_out)
            wk_head, wk_tail = _split_wrapper_tail(wk_out, wk_sentinel_m.group(0) if wk_sentinel_m else None)
            wk_raw = extract_delimited_block(wk_tail, RESULT_BEGIN, RESULT_END, json_block=True) or extract_delimited_block(wk_head, RESULT_BEGIN, RESULT_END, json_block=True)
            wk_parsed: dict[str, Any] = {}
            if wk_raw:
                try:
                    wk_parsed = json.loads(wk_raw)
                except json.JSONDecodeError:
                    wk_parsed = {}
            standalone_wk_res = {
                "tested": True,
                "mode": "standalone_patch",
                "exit_code": wk_rc,
                "runtime_ms": wk_ms,
                "discrepancy_resolved": (wk_rc == 0 and not wk_to and wk_parsed.get("discrepancy_resolved") is True),
                "workaround_value": wk_parsed.get("workaround_value"),
                "stdout_excerpt": wk_head.split(PKGS_BEGIN)[0].strip()[-2000:],
                "stderr_excerpt": wk_err.strip()[-1000:],
            }

        os.chmod(staged_dir, 0o755)

    # Prefer container-emitted /tmp/work/result.json, RUNTIME, and PKGS strictly after the per-run wrapper sentinel
    sentinel_m = re.search(r"---ERRATADB_WRAPPER_SENTINEL:[0-9a-f]{32}---", stdout)
    script_stdout, wrapper_tail = _split_wrapper_tail(stdout, sentinel_m.group(0) if sentinel_m else None)
    result_raw = extract_delimited_block(wrapper_tail, RESULT_BEGIN, RESULT_END, json_block=True)
    if result_raw is None:
        result_raw = extract_delimited_block(script_stdout, RESULT_BEGIN, RESULT_END, json_block=True)
    pkgs_raw = extract_delimited_block(wrapper_tail, PKGS_BEGIN, PKGS_END, json_block=True)
    runtime_raw = extract_delimited_block(wrapper_tail, RUNTIME_BEGIN, RUNTIME_END) or ""

    parsed_result: dict[str, Any] = {}
    if result_raw:
        try:
            parsed_result = json.loads(result_raw)
        except json.JSONDecodeError as exc:
            stderr = f"{stderr}\n[runner] JSON decode error on result block: {exc}"
    else:
        stderr = (
            f"{stderr}\n[runner] Missing result JSON block"
            if stderr
            else "[runner] Missing result JSON block"
        )

    all_pkgs: dict[str, str] = {}
    installed_pkgs: dict[str, str] = {}
    if pkgs_raw:
        try:
            raw_pkgs = json.loads(pkgs_raw)
            if isinstance(raw_pkgs, dict):
                all_pkgs = {str(k): str(v) for k, v in raw_pkgs.items()}
                interesting = {k.lower() for k in packages.keys()} | {
                    entry["target"]["package"].lower(),
                    "deseq2", "apeglm", "limma", "edger", "sva", "lmqcm", "pydeseq2",
                    "numpy", "pandas", "scipy", "statsmodels", "anndata",
                }
                installed_pkgs = {k: str(v) for k, v in sorted(all_pkgs.items()) if k.lower() in interesting}
        except json.JSONDecodeError:
            all_pkgs = {}
            installed_pkgs = {}

    target_pkg = str(entry["target"]["package"])
    target_pkg_verified, observed_target_ver = _match_target_package(target_pkg, all_pkgs)

    sandbox_exec_status = "timed_out" if timed_out else ("passed" if rc == 0 else "failed")
    reproduced, noop_reason = evaluate_reproduction_honesty(
        entry,
        parsed_result,
        rc=rc,
        timed_out=timed_out,
        target_pkg_verified=target_pkg_verified,
    )
    if noop_reason:
        stderr = f"{stderr}\n{noop_reason}" if stderr else noop_reason

    if standalone_wk_res is not None:
        workaround_execution: dict[str, Any] | None = standalone_wk_res
        workaround_tested = True
        discrepancy_resolved: bool | None = standalone_wk_res["discrepancy_resolved"]
    else:
        workaround_tested = parsed_result.get("workaround_tested") is True
        raw_resolved = parsed_result.get("discrepancy_resolved")
        discrepancy_resolved = raw_resolved if isinstance(raw_resolved, bool) else None
        workaround_execution = (
            {
                "tested": True,
                "mode": "inline_paired",
                "exit_code": None,
                "runtime_ms": None,
                "discrepancy_resolved": discrepancy_resolved is True,
                "workaround_value": parsed_result.get("workaround_value"),
                "stdout_excerpt": "",
                "stderr_excerpt": "",
            }
            if workaround_tested
            else None
        )

    if reproduced and workaround_tested and discrepancy_resolved is True:
        proposed_badge = "workaround_verified"
    elif reproduced:
        proposed_badge = "verified"
    else:
        proposed_badge = "unreproducible"

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Sandbox execution ALWAYS produces an execution_only receipt and NEVER fabricates
    # scientific honesty approval or severity validation. Promotion to verified/workaround_verified
    # requires an independent adjudication step (scripts/approve_audit.py or agents/auditor_agent.py).
    badge = "pending" if reproduced else "unreproducible"
    scientific_audit_status = "execution_only" if reproduced else "pending"
    audited_by_out: str | None = None
    auditor_verdict: dict[str, Any] | None = None

    input_digests: dict[str, Any] = {
        "entry.yaml#scientific_spec": manifest_digests["entry.scientific.json"],
        script_file: manifest_digests[script_file],
        env_file: manifest_digests[env_file],
        "manifest_files": manifest_digests,
    }
    if patch_file and patch_file in manifest_digests:
        input_digests[patch_file] = manifest_digests[patch_file]

    clean_stdout = stdout.split(PKGS_BEGIN)[0].strip()

    raw_max_diff = parsed_result.get("max_abs_diff")
    max_abs_diff = (
        raw_max_diff
        if isinstance(raw_max_diff, (int, float)) and not isinstance(raw_max_diff, bool)
        else None
    )

    runner_identity = os.environ.get("GITHUB_WORKFLOW_REF") or (
        "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local-runner"
    )
    report: dict[str, Any] = {
        "schema_version": "1.0",
        "entry_id": entry["id"],
        "executed_at": now_iso,
        "execution_mode": "docker_isolated",
        "network_disabled": True,
        "dependency_prep_network": True,
        "mre_execution_network": False,
        "container_image": image,
        "container_image_digest": img_digest,
        "runner_identity": runner_identity,
        "target_package_verified": target_pkg_verified,
        "observed_target_version": observed_target_ver,
        "sandbox_execution_status": sandbox_exec_status,
        "scientific_audit_status": scientific_audit_status,
        "audited_by": audited_by_out,
        "proposed_badge": proposed_badge,
        "input_digests": input_digests,
        "installed_packages": installed_pkgs,
        "runtime_info": runtime_raw.strip(),
        "repro_execution": {
            "exit_code": rc,
            "runtime_ms": elapsed_ms,
            "timed_out": timed_out,
            "reproduced": reproduced,
            "metric_name": str(parsed_result.get("metric_name", "")),
            "expected_value": parsed_result.get("expected_value"),
            "actual_value": parsed_result.get("actual_value"),
            "max_abs_diff": max_abs_diff,
            "discrepancy_resolved": discrepancy_resolved,
            "workaround_value": parsed_result.get("workaround_value"),
            "details": parsed_result.get("details") if isinstance(parsed_result.get("details"), dict) else {},
            "stdout_excerpt": clean_stdout[-4000:],
            "stderr_excerpt": stderr.strip()[-2000:],
        },
        "workaround_execution": workaround_execution,
        "auditor_verdict": auditor_verdict,
        "badge": badge,
    }

    report = maybe_sign_report(report)
    if write_verification_file:
        verif_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if update_entry:
        raw_yaml = entry_yaml_path.read_text(encoding="utf-8")
        parts = re.split(r"(?m)^verification:\s*$", raw_yaml, maxsplit=1)
        if len(parts) == 2:
            head, verif_block = parts
            verif_block = re.sub(r'(?m)^(\s+badge:\s*)"?[^"\n]+"?$', rf'\1"{badge}"', verif_block)
            verif_block = re.sub(r'(?m)^(\s+verified_at:\s*)"?[^"\n]+"?$', rf'\1"{now_iso}"', verif_block)
            verif_block = re.sub(r'(?m)^(\s+execution_mode:\s*)"?[^"\n]+"?$', r'\1"docker_isolated"', verif_block)
            raw_yaml = head + "verification:" + verif_block
            entry_yaml_path.write_text(raw_yaml, encoding="utf-8")

    print(
        f"[DONE] {entry['id']}: badge={badge}, reproduced={reproduced}, "
        f"target_pkg={target_pkg}@{observed_target_ver} (verified={target_pkg_verified}), "
        f"resolved={discrepancy_resolved}, runtime={elapsed_ms}ms",
        file=sys.stderr,
    )
    return report


def execute_entry(
    entry_dir: Path,
    *,
    update_entry: bool = False,
    rebuild_env: bool = False,
    override_target_version: str | None = None,
    override_bioc_release: str | None = None,
    override_cran_snapshot: str | None = None,
) -> dict[str, Any]:
    """Execute an advisory MRE inside the 2-stage isolated Docker sandbox.

    When ``override_target_version`` (or ``override_bioc_release`` / ``override_cran_snapshot``) is
    provided, copies the validated entry manifest files into an isolated temp directory, rewrites
    ONLY the target package version pin in the temp ``env.yaml`` (never mutating the source
    ``entry_dir/env.yaml``, ``entry.yaml``, or ``verification.json``), runs the exact same 2-stage
    sandbox, and attaches ``version_classification`` via ``classify_version_run()``.
    """
    is_override = any(
        val is not None
        for val in (override_target_version, override_bioc_release, override_cran_snapshot)
    )
    if not is_override:
        return _execute_entry_core(
            entry_dir,
            update_entry=update_entry,
            rebuild_env=rebuild_env,
            write_verification_file=True,
            catch_stage_a_error=False,
        )

    if update_entry:
        raise ValueError("--update-entry cannot be used with --override-target-version or --override-bioc-release")
    if override_target_version is not None and str(override_target_version).strip() == "":
        raise ValueError("--override-target-version cannot be empty or whitespace")
    if override_bioc_release is not None and str(override_bioc_release).strip() == "":
        raise ValueError("--override-bioc-release cannot be empty or whitespace")
    if override_cran_snapshot is not None and str(override_cran_snapshot).strip() == "":
        raise ValueError("--override-cran-snapshot cannot be empty or whitespace")

    entry_yaml_path = safe_entry_file(entry_dir, "entry.yaml", "entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    repro_cfg = entry["reproduction"]
    script_file = repro_cfg["script_file"]
    env_file = repro_cfg["env_file"]
    env_path = safe_entry_file(entry_dir, env_file, "reproduction.env_file")
    script_path = safe_entry_file(entry_dir, script_file, "reproduction.script_file")
    patch_file = repro_cfg.get("patch_file")
    patch_path: Path | None = None
    if patch_file:
        patch_path = safe_entry_file(entry_dir, patch_file, "reproduction.patch_file")
        if not patch_path.is_file():
            raise FileNotFoundError(f"Declared reproduction.patch_file not found: {patch_path}")

    env_data = yaml.safe_load(env_path.read_text(encoding="utf-8"))
    target_pkg = str((entry.get("target") or {}).get("package", "")).strip()
    if override_target_version is not None and str(override_target_version).strip() != "":
        rewritten_env = rewrite_env_target_version(
            env_data,
            target_pkg,
            str(override_target_version).strip(),
            override_bioc_release=override_bioc_release,
            override_cran_snapshot=override_cran_snapshot,
        )
    else:
        # Only bioc_release / cran_snapshot overridden; preserve target version pin
        lang, cleaned = validate_env_spec(env_data)
        _, current_pin = _match_target_package(target_pkg, cleaned)
        if not current_pin:
            raise ValueError(f"Target package {target_pkg!r} not found in {env_file}")
        rewritten_env = rewrite_env_target_version(
            env_data,
            target_pkg,
            current_pin,
            override_bioc_release=override_bioc_release,
            override_cran_snapshot=override_cran_snapshot,
        )

    rewritten_lang, rewritten_pkgs = validate_env_spec(rewritten_env, allow_latest_snapshot=True)
    override_exact_pins: set[str] | None = None
    if rewritten_lang == "r":
        target_env_key = _resolve_target_package_key(target_pkg, rewritten_pkgs, rewritten_lang)
        if not target_env_key:
            raise ValueError(f"Target package {target_pkg!r} missing from rewritten {env_file}")
        override_exact_pins = {target_env_key}

    with tempfile.TemporaryDirectory(prefix="erratadb-override-") as tmp_root:
        tmp_entry = Path(tmp_root) / entry_dir.name
        tmp_entry.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry_yaml_path, tmp_entry / "entry.yaml")
        shutil.copyfile(script_path, tmp_entry / script_file)
        if patch_file and patch_path is not None:
            shutil.copyfile(patch_path, tmp_entry / patch_file)
        (tmp_entry / env_file).write_text(
            yaml.safe_dump(rewritten_env, sort_keys=False),
            encoding="utf-8",
        )

        report = _execute_entry_core(
            tmp_entry,
            update_entry=False,
            rebuild_env=rebuild_env,
            write_verification_file=False,
            catch_stage_a_error=True,
            exact_pin_packages=override_exact_pins,
            allow_latest_snapshot=True,
        )

    if "stage_a_status" not in report:
        report["stage_a_status"] = "passed"
    if override_target_version is not None:
        report["override_target_version"] = str(override_target_version).strip()
    if override_bioc_release is not None:
        report["override_bioc_release"] = str(override_bioc_release).strip()
    report["version_classification"] = classify_version_run(report, entry)
    report = maybe_sign_report(report)
    return report


SAFE_BATCH_VER_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._\-+]{0,63}$")
SAFE_TARBALL_URL_RE = re.compile(
    r"^https://(?:github\.com|gitlab\.com|git\.bioconductor\.org)/[A-Za-z0-9._/\-]+\.tar\.gz$"
)


def execute_entry_version_batch(
    entry_dir: Path,
    versions: list[str],
    *,
    override_bioc_release: str | None = None,
    override_cran_snapshot: str | None = None,
    version_bioc_releases: dict[str, str] | None = None,
    version_tarball_urls: dict[str, str] | None = None,
    rebuild_env: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run multiple target package versions of one MRE inside ONE Stage A + ONE air-gapped Stage B container.

    All versions in ``versions`` must share the same base container image (e.g. Python 3.12, CRAN, or
    one Bioconductor release/devel cycle). Non-target dependencies are installed once into ``/batch/base``,
    each target version is installed into an isolated ``/batch/vers/<ver>`` directory (Stage A), and
    every Stage-A-passing version is executed inside a single ``--network=none --read-only`` Stage B
    container with isolated ``PYTHONPATH`` / ``R_LIBS``.
    """
    cleaned_versions: list[str] = []
    seen_vers: set[str] = set()
    for raw_v in versions:
        v = str(raw_v or "").strip()
        if not v:
            continue
        if not SAFE_BATCH_VER_RE.fullmatch(v):
            raise ValueError(f"Unsafe batch version string: {raw_v!r}")
        if v not in seen_vers:
            seen_vers.add(v)
            cleaned_versions.append(v)
    if not cleaned_versions:
        return {}

    cfg = load_config()
    sandbox_cfg = cfg.get("sandbox", {})
    entry_yaml_path = safe_entry_file(entry_dir, "entry.yaml", "entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    repro_cfg = entry["reproduction"]
    script_file = repro_cfg["script_file"]
    env_file = repro_cfg["env_file"]
    env_path = safe_entry_file(entry_dir, env_file, "reproduction.env_file")
    script_path = safe_entry_file(entry_dir, script_file, "reproduction.script_file")
    env_data = yaml.safe_load(env_path.read_text(encoding="utf-8"))
    target_eco_batch = str((entry.get("target") or {}).get("ecosystem", "")).strip().lower() or None
    lang, packages = validate_env_spec(env_data, allow_latest_snapshot=True, ecosystem=target_eco_batch)
    target_pkg = str((entry.get("target") or {}).get("package", "")).strip()
    target_env_key = _resolve_target_package_key(target_pkg, packages, lang)
    if not target_env_key:
        raise ValueError(f"Target package {target_pkg!r} not found in {env_file}")

    base_packages = {k: v for k, v in packages.items() if k != target_env_key}
    bioc_release = (
        str(override_bioc_release).strip()
        if override_bioc_release
        else (str(env_data.get("bioconductor_release") or "").strip() or None)
    )
    cran_snapshot = (
        str(override_cran_snapshot).strip()
        if override_cran_snapshot
        else str(env_data.get("cran_snapshot") or DEFAULT_P3M_CRAN_SNAPSHOT).strip()
    )
    if lang == "python":
        image = os.environ.get("ERRATADB_PY_IMAGE", sandbox_cfg.get("python_image", "erratadb-sandbox-py:local"))
        image_digest = docker_image_digest(image)
    else:
        image, image_digest = resolve_r_sandbox_image(
            bioc_release,
            sandbox_cfg.get("r_image", "erratadb-sandbox-r:local"),
        )
    timeout_s = int(sandbox_cfg.get("timeout_seconds", 120))
    memory = str(sandbox_cfg.get("memory_limit", "4g"))
    cpus = str(sandbox_cfg.get("cpus", 2))
    pids = str(sandbox_cfg.get("pids_limit", 128))
    tmpfs_size = str(sandbox_cfg.get("tmpfs_size", "512m"))

    cleaned_ver_bioc: dict[str, str] = {}
    for raw_v, raw_b in (version_bioc_releases or {}).items():
        v_k = str(raw_v or "").strip()
        b_v = str(raw_b or "").strip()
        if v_k and b_v:
            if not SAFE_BIOC_RELEASE.match(b_v):
                raise ValueError(f"Invalid version_bioc_releases entry for {v_k!r}: {b_v!r}")
            cleaned_ver_bioc[v_k] = b_v

    cleaned_tar_urls: dict[str, str] = {}
    for raw_v, raw_u in (version_tarball_urls or {}).items():
        v_k = str(raw_v or "").strip()
        u_v = str(raw_u or "").strip()
        if v_k and u_v:
            if not SAFE_TARBALL_URL_RE.fullmatch(u_v) or ".." in u_v:
                raise ValueError(f"Unsafe version_tarball_urls entry for {v_k!r}: {u_v!r}")
            cleaned_tar_urls[v_k] = u_v

    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    batch_hash_payload: dict[str, Any] = {
        "mode": "batch_v2",
        "lang": lang,
        "target_pkg": target_env_key,
        "base_packages": base_packages,
        "versions": cleaned_versions,
        "bioc_release": bioc_release,
        "version_bioc_releases": cleaned_ver_bioc,
        "cran_snapshot": cran_snapshot if lang == "r" else None,
        "image_digest": image_digest,
    }
    if cleaned_tar_urls:
        batch_hash_payload["version_tarball_urls"] = cleaned_tar_urls
    batch_hash = sha256_canonical_json(batch_hash_payload)[:16]
    batch_dir = CACHE_ROOT / f"batch-{lang}-{batch_hash}"
    ready_marker = batch_dir / ".ready"

    with _cache_dir_lock(batch_dir.name):
        if rebuild_env and batch_dir.exists():
            shutil.rmtree(batch_dir)
        if not ready_marker.exists():
            if batch_dir.exists():
                shutil.rmtree(batch_dir)
            batch_dir.mkdir(parents=True, exist_ok=True)
            (batch_dir / "stage_a").mkdir(parents=True, exist_ok=True)
            (batch_dir / "vers").mkdir(parents=True, exist_ok=True)

            if lang == "python":
                base_specs = [
                    f"{k}{str(v).strip()}"
                    if str(v).strip().startswith(("==", ">=", "<=", "~=", "!=", ">", "<"))
                    else f"{k}=={str(v).strip()}"
                    for k, v in sorted(base_packages.items())
                ]
                base_install = (
                    f"uv pip install --python /batch/base/bin/python --no-cache --only-binary=:all: {' '.join(shlex.quote(s) for s in base_specs)}"
                    if base_specs
                    else "true"
                )
                vers_json = json.dumps(cleaned_versions)
                stage_a_py = (
                    "set -euo pipefail; "
                    "uv venv --seed /batch/base >/dev/null 2>&1 || python3 -m venv /batch/base; "
                    f"{base_install}; "
                    "python3 - <<'PY'\n"
                    "import json, pathlib, subprocess\n"
                    f"pkg = {target_env_key!r}\n"
                    f"versions = {vers_json}\n"
                    "for ver in versions:\n"
                    "    vdir = pathlib.Path('/batch/vers') / ver\n"
                    "    vdir.mkdir(parents=True, exist_ok=True)\n"
                    "    spec = f'{pkg}=={ver}'\n"
                    "    proc = subprocess.run(['uv', 'pip', 'install', '--python', '/batch/base/bin/python', '--no-cache', '--only-binary=:all:', '--no-deps', '--target', str(vdir), spec], capture_output=True, text=True)\n"
                    "    if proc.returncode != 0:\n"
                    "        proc = subprocess.run(['uv', 'pip', 'install', '--python', '/batch/base/bin/python', '--no-cache', '--only-binary=:all:', '--target', str(vdir), spec], capture_output=True, text=True)\n"
                    "    status = {'ok': proc.returncode == 0, 'error': (proc.stderr or proc.stdout)[-1200:] if proc.returncode != 0 else ''}\n"
                    "    (pathlib.Path('/batch/stage_a') / f'{ver}.json').write_text(json.dumps(status), encoding='utf-8')\n"
                    "PY\n"
                    "chmod -R a+rX /batch"
                )
                stage_a_cmd = [
                    "docker", "run", "--rm",
                    "--user", f"{os.getuid()}:{os.getgid()}",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges:true",
                    "--memory=4g", f"--cpus={min(os.cpu_count() or 2, max(2, _stage_a_ncpus()))}",
                    "-e", "HOME=/tmp",
                    "-e", "UV_CACHE_DIR=/tmp/uv-cache",
                    "-v", f"{batch_dir}:/batch:rw",
                    image,
                    "bash", "-lc", stage_a_py,
                ]
            else:
                snap_clean = str(cran_snapshot or DEFAULT_P3M_CRAN_SNAPSHOT).strip()
                if not SAFE_CRAN_SNAPSHOT.match(snap_clean):
                    raise ValueError(f"Invalid cran_snapshot: {cran_snapshot!r}")
                bioc_clean = str(bioc_release or "").strip() or None
                if bioc_clean and not SAFE_BIOC_RELEASE.match(bioc_clean):
                    raise ValueError(f"Invalid bioconductor_release: {bioc_release!r}")
                cran_url = (
                    "https://packagemanager.posit.co/cran/__linux__/noble/latest"
                    if snap_clean == "latest"
                    else f"https://packagemanager.posit.co/cran/__linux__/noble/{snap_clean}"
                )
                repo_setup = (
                    f"options(repos = c(CRAN = '{cran_url}')); "
                    + (
                        f"if (requireNamespace('BiocManager', quietly = TRUE)) tryCatch(options(repos = c(BiocManager::repositories(version = '{bioc_clean}'), CRAN = '{cran_url}')), error = function(e) NULL); "
                        if bioc_clean
                        else ""
                    )
                )
                r_base_setup = (
                    _build_stage_a_r_cmd(
                        base_packages,
                        bioc_release=None,
                        cran_snapshot=snap_clean,
                        exact_pin_packages=set(),
                        allow_unpinned_all=True,
                    ).replace("/env/rlib", "/batch/base")
                    if base_packages
                    else f"dir.create('/batch/base', recursive = TRUE, showWarnings = FALSE); {repo_setup}"
                )
                r_vers_vec = ", ".join(f"'{v}'" for v in cleaned_versions)
                bioc_map_pairs = ", ".join(
                    f"'{v}' = '{cleaned_ver_bioc.get(v, bioc_clean or '')}'"
                    for v in cleaned_versions
                )
                tar_url_pairs = ", ".join(
                    f"'{v}' = '{cleaned_tar_urls.get(v, '')}'"
                    for v in cleaned_versions
                )
                bioc_tar_str = bioc_clean or ""
                r_loop = (
                    "dir.create('/batch/base', recursive = TRUE, showWarnings = FALSE)\n"
                    "dir.create('/batch/vers', recursive = TRUE, showWarnings = FALSE)\n"
                    "dir.create('/batch/stage_a', recursive = TRUE, showWarnings = FALSE)\n"
                    f"tryCatch({{ {r_base_setup} }}, error = function(e) message('Stage A base setup warning: ', conditionMessage(e)))\n"
                    + _r_cached_tarball_helper() + "\n"
                    f"target_pkg <- '{target_env_key}'\n"
                    f"default_bioc_rel <- '{bioc_tar_str}'\n"
                    f"bioc_rel_map <- c({bioc_map_pairs})\n"
                    f"tar_url_map <- c({tar_url_pairs})\n"
                    f"batch_vers <- c({r_vers_vec})\n"
                    "for (ver in batch_vers) {\n"
                    "  vdir <- file.path('/batch/vers', ver)\n"
                    "  dir.create(vdir, recursive = TRUE, showWarnings = FALSE)\n"
                    "  .libPaths(c(vdir, '/batch/base', .libPaths()))\n"
                    "  ok <- FALSE; err_msg <- ''\n"
                    "  bioc_rel_str <- if (!is.null(bioc_rel_map[[ver]]) && nzchar(bioc_rel_map[[ver]])) bioc_rel_map[[ver]] else default_bioc_rel\n"
                    "  turl <- if (!is.null(tar_url_map[[ver]]) && nzchar(tar_url_map[[ver]])) tar_url_map[[ver]] else ''\n"
                    "  tryCatch({\n"
                    "    tf <- NULL\n"
                    "    if (nzchar(turl)) {\n"
                    "      dir.create('/pkgcache/tarballs/git', recursive = TRUE, showWarnings = FALSE)\n"
                    "      cpath_g <- file.path('/pkgcache/tarballs/git', sprintf('%s_%s.tar.gz', target_pkg, ver))\n"
                    "      if (file.exists(cpath_g) && file.info(cpath_g)$size > 100) {\n"
                    "        tf <- cpath_g\n"
                    "      } else {\n"
                    "        tmp_g <- tempfile(fileext = '.tar.gz')\n"
                    "        ok_dl <- tryCatch({ download.file(turl, tmp_g, mode = 'wb', quiet = TRUE); file.exists(tmp_g) && file.info(tmp_g)$size > 100 }, error = function(e) FALSE)\n"
                    "        if (isTRUE(ok_dl)) {\n"
                    "          tryCatch(file.copy(tmp_g, cpath_g, overwrite = TRUE), error = function(e) NULL)\n"
                    "          tf <- tmp_g\n"
                    "        }\n"
                    "      }\n"
                    "    }\n"
                    "    if (is.null(tf)) {\n"
                    "      tf <- erratadb_fetch_tarball(target_pkg, ver, bioc_rel_str)\n"
                    "    }\n"
                    "    if (!is.null(tf) && file.exists(tf)) {\n"
                    "      td <- tempfile(); dir.create(td); try(untar(tf, exdir = td), silent = TRUE)\n"
                    "      dcf_cands <- list.files(td, pattern = '^DESCRIPTION$', recursive = TRUE, full.names = TRUE)\n"
                    "      pkg_src <- if (length(dcf_cands) > 0L) dirname(dcf_cands[which.min(nchar(dcf_cands))]) else NULL\n"
                    "      dcf_p <- if (!is.null(pkg_src)) file.path(pkg_src, 'DESCRIPTION') else file.path(td, target_pkg, 'DESCRIPTION')\n"
                    "      if (file.exists(dcf_p)) {\n"
                    "        dcf <- tryCatch(read.dcf(dcf_p, fields = c('Depends', 'Imports', 'LinkingTo')), error = function(e) NULL)\n"
                    "        if (!is.null(dcf)) {\n"
                    "          raw_d <- paste(na.omit(as.character(dcf)), collapse = ',')\n"
                    "          deps <- unique(trimws(sub('\\\\s*\\\\(.*$', '', unlist(strsplit(raw_d, ',')))))\n"
                    "          deps <- setdiff(deps[nzchar(deps)], c('R', rownames(installed.packages())))\n"
                    f"          if (length(deps) > 0L) tryCatch(BiocManager::install(deps, lib = '/batch/base', update = FALSE, ask = FALSE, Ncpus = {_stage_a_ncpus()}L), error = function(e) tryCatch(install.packages(deps, lib = '/batch/base', Ncpus = {_stage_a_ncpus()}L), error = function(e2) NULL))\n"
                    "        }\n"
                    "      }\n"
                    "      inst_target <- if (!is.null(pkg_src) && dir.exists(pkg_src)) pkg_src else tf\n"
                    f"      tryCatch(install.packages(inst_target, repos = NULL, type = 'source', lib = vdir, INSTALL_opts = c('--no-multiarch', '--no-help'), Ncpus = {_stage_a_ncpus()}L), error = function(e) NULL)\n"
                    "      unlink(td, recursive = TRUE)\n"
                    "    }\n"
                    "    if ((!(target_pkg %in% rownames(installed.packages(lib.loc = vdir))) || as.character(packageVersion(target_pkg, lib.loc = vdir)) != ver) && requireNamespace('remotes', quietly = TRUE)) {\n"
                    f"      try(remotes::install_version(target_pkg, version = ver, lib = vdir, upgrade = 'never', dependencies = FALSE, quiet = TRUE, Ncpus = {_stage_a_ncpus()}L), silent = TRUE)\n"
                    "    }\n"
                    "    if (!(target_pkg %in% rownames(installed.packages(lib.loc = vdir))) || as.character(packageVersion(target_pkg, lib.loc = vdir)) != ver) {\n"
                    "      if (requireNamespace('BiocManager', quietly = TRUE)) {\n"
                    "        if (nzchar(bioc_rel_str)) {\n"
                    f"          tryCatch(BiocManager::install(target_pkg, lib = vdir, version = bioc_rel_str, update = FALSE, ask = FALSE, force = TRUE, Ncpus = {_stage_a_ncpus()}L), error = function(e) {{ err_msg <<- conditionMessage(e) }})\n"
                    "        } else {\n"
                    f"          tryCatch(BiocManager::install(target_pkg, lib = vdir, update = FALSE, ask = FALSE, force = TRUE, Ncpus = {_stage_a_ncpus()}L), error = function(e) {{ err_msg <<- conditionMessage(e) }})\n"
                    "        }\n"
                    "      } else {\n"
                    f"        tryCatch(install.packages(target_pkg, lib = vdir, Ncpus = {_stage_a_ncpus()}L), error = function(e) {{ err_msg <<- conditionMessage(e) }})\n"
                    "      }\n"
                    "    }\n"
                    "    if (target_pkg %in% rownames(installed.packages(lib.loc = vdir)) && as.character(packageVersion(target_pkg, lib.loc = vdir)) == ver) {\n"
                    "      ok <- TRUE\n"
                    "    } else if (!nzchar(err_msg)) {\n"
                    "      obs <- if (target_pkg %in% rownames(installed.packages(lib.loc = vdir))) as.character(packageVersion(target_pkg, lib.loc = vdir)) else 'missing'\n"
                    "      err_msg <- paste0('Requested ', target_pkg, '==', ver, ' but got ', obs)\n"
                    "    }\n"
                    "  }, error = function(e) { err_msg <<- conditionMessage(e) })\n"
                    "  writeLines(sprintf('{\"ok\": %s, \"error\": %s}', if (ok) 'true' else 'false', jsonlite::toJSON(err_msg, auto_unbox = TRUE)), file.path('/batch/stage_a', paste0(ver, '.json')))\n"
                    "}\n"
                )
                batch_script = (
                    "set -e\n"
                    "Rscript - <<'__ERRATADB_STAGE_A_EOF__'\n"
                    f"{r_loop}\n"
                    "__ERRATADB_STAGE_A_EOF__\n"
                    "chmod -R a+rX /batch"
                )
                stage_a_cmd = [
                    "docker", "run", "--rm",
                    "--user", f"{os.getuid()}:{os.getgid()}",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges:true",
                    "--memory=4g", f"--cpus={min(os.cpu_count() or 2, max(2, _stage_a_ncpus()))}",
                    "-e", "HOME=/tmp",
                    "-e", "TMPDIR=/tmp",
                    "-e", "BIOCONDUCTOR_USE_CONTAINER_REPOSITORY=TRUE",
                    "-v", f"{batch_dir}:/batch:rw",
                    *_stage_a_cache_docker_args(),
                    image,
                    "bash", "-lc", batch_script,
                ]

            print(f"[Stage A Batch] Preparing {len(cleaned_versions)} {lang} versions in 1 container ({batch_dir.name})...", file=sys.stderr)
            proc_a = subprocess.run(stage_a_cmd, capture_output=True, text=True, timeout=max(600, 120 * len(cleaned_versions)))
            if proc_a.returncode != 0:
                raise StageAInstallError(
                    f"Batch Stage A failed (exit {proc_a.returncode}):\n{proc_a.stderr[-2000:]}"
                )
            ready_marker.write_text(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n", encoding="utf-8")

    # Classify Stage A per-version results
    stage_a_ok: list[str] = []
    results_by_ver: dict[str, dict[str, Any]] = {}
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for ver in cleaned_versions:
        st_file = batch_dir / "stage_a" / f"{ver}.json"
        st_data = json.loads(st_file.read_text(encoding="utf-8")) if st_file.is_file() else {"ok": False, "error": "missing stage_a receipt"}
        if st_data.get("ok"):
            stage_a_ok.append(ver)
        else:
            fail_rep: dict[str, Any] = {
                "schema_version": "1.0",
                "entry_id": entry["id"],
                "executed_at": now_iso,
                "execution_mode": "docker_isolated",
                "network_disabled": True,
                "dependency_prep_network": True,
                "mre_execution_network": False,
                "container_image": image,
                "container_image_digest": image_digest,
                "target_package_verified": False,
                "observed_target_version": None,
                "sandbox_execution_status": "failed",
                "stage_a_status": "failed",
                "stage_a_error": str(st_data.get("error") or "Stage A batch install failed")[:2000],
                "override_target_version": ver,
                "repro_execution": {"exit_code": -1, "runtime_ms": 0, "timed_out": False, "reproduced": False},
                "badge": "unreproducible",
            }
            fail_rep["version_classification"] = classify_version_run(fail_rep, entry)
            results_by_ver[ver] = fail_rep

    if not stage_a_ok:
        return results_by_ver

    # Stage B: ONE --network=none container looping over every Stage-A-passed version
    with tempfile.TemporaryDirectory(prefix="erratadb-batch-work-") as tmp_ws:
        ws = Path(tmp_ws)
        shutil.copyfile(entry_yaml_path, ws / "entry.yaml")
        shutil.copyfile(script_path, ws / script_file)
        if repro_cfg.get("patch_file"):
            p_path = safe_entry_file(entry_dir, repro_cfg["patch_file"], "reproduction.patch_file")
            if p_path.is_file():
                shutil.copyfile(p_path, ws / repro_cfg["patch_file"])

        quoted_script = shlex.quote(f"/workspace/{script_file}")
        ver_list_sh = " ".join(shlex.quote(v) for v in stage_a_ok)
        if lang == "python":
            stage_b_loop = (
                "set +e; "
                f"for VER in {ver_list_sh}; do "
                "find /tmp/work -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true; "
                "T0=$(date +%s%3N); "
                f"PYTHONPATH=\"/batch/vers/$VER\" timeout {timeout_s} /batch/base/bin/python {quoted_script} >/tmp/work/stdout.txt 2>/tmp/work/stderr.txt; "
                "RC=$?; T1=$(date +%s%3N); DT=$((T1-T0)); "
                "echo \"---ERRATADB_BATCH_VER_BEGIN:$VER---\"; "
                "echo \"EXIT_CODE=$RC\"; echo \"RUNTIME_MS=$DT\"; "
                f"if [ -f /tmp/work/result.json ]; then echo '{RESULT_BEGIN}'; cat /tmp/work/result.json; echo ''; echo '{RESULT_END}'; fi; "
                "echo '---BATCH_STDOUT_BEGIN---'; tail -c 16384 /tmp/work/stdout.txt; echo ''; echo '---BATCH_STDOUT_END---'; "
                "echo '---BATCH_STDERR_BEGIN---'; tail -c 8192 /tmp/work/stderr.txt; echo ''; echo '---BATCH_STDERR_END---'; "
                f"echo '{PKGS_BEGIN}'; "
                "PYTHONPATH=\"/batch/vers/$VER\" /batch/base/bin/python -c 'import glob, importlib.metadata, json, os; paths=[os.environ[\"PYTHONPATH\"]] + glob.glob(\"/batch/base/lib/python*/site-packages\") + glob.glob(\"/batch/base/lib64/python*/site-packages\"); print(json.dumps({d.metadata[\"Name\"]: d.version for d in importlib.metadata.distributions(path=paths) if d.metadata.get(\"Name\")}, sort_keys=True))'; "
                f"echo '{PKGS_END}'; "
                "echo \"---ERRATADB_BATCH_VER_END:$VER---\"; "
                "done"
            )
        else:
            stage_b_loop = (
                "set +e; "
                f"for VER in {ver_list_sh}; do "
                "find /tmp/work -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true; "
                "T0=$(date +%s%3N); "
                f"R_LIBS=\"/batch/vers/$VER:/batch/base\" R_LIBS_USER=\"/batch/vers/$VER:/batch/base\" timeout {timeout_s} Rscript {quoted_script} >/tmp/work/stdout.txt 2>/tmp/work/stderr.txt; "
                "RC=$?; T1=$(date +%s%3N); DT=$((T1-T0)); "
                "echo \"---ERRATADB_BATCH_VER_BEGIN:$VER---\"; "
                "echo \"EXIT_CODE=$RC\"; echo \"RUNTIME_MS=$DT\"; "
                f"if [ -f /tmp/work/result.json ]; then echo '{RESULT_BEGIN}'; cat /tmp/work/result.json; echo ''; echo '{RESULT_END}'; fi; "
                "echo '---BATCH_STDOUT_BEGIN---'; tail -c 16384 /tmp/work/stdout.txt; echo ''; echo '---BATCH_STDOUT_END---'; "
                "echo '---BATCH_STDERR_BEGIN---'; tail -c 8192 /tmp/work/stderr.txt; echo ''; echo '---BATCH_STDERR_END---'; "
                f"echo '{PKGS_BEGIN}'; "
                "R_LIBS=\"/batch/vers/$VER:/batch/base\" R_LIBS_USER=\"/batch/vers/$VER:/batch/base\" Rscript -e 'suppressPackageStartupMessages(library(jsonlite)); ip <- installed.packages(); v <- setNames(as.list(ip[, \"Version\"]), ip[, \"Package\"]); cat(toJSON(v, auto_unbox=TRUE), \"\\n\")'; "
                f"echo '{PKGS_END}'; "
                "echo \"---ERRATADB_BATCH_VER_END:$VER---\"; "
                "done"
            )

        cname = f"erratadb-sb-batch-{uuid.uuid4().hex[:10]}"
        stage_b_cmd = [
            "docker", "run", "--rm",
            "--name", cname,
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user", f"{os.getuid()}:{os.getgid()}",
            f"--memory={memory}",
            f"--cpus={cpus}",
            f"--pids-limit={pids}",
            "--tmpfs", f"/tmp/work:rw,nosuid,size={tmpfs_size},mode=1777",
            "--tmpfs", "/tmp:rw,nosuid,size=256m,mode=1777",
            "-e", "HOME=/tmp/work",
            "-e", "TMPDIR=/tmp/work",
            "-e", "ERRATADB_SANDBOX=1",
            "-e", "OPENBLAS_NUM_THREADS=2",
            "-e", "OMP_NUM_THREADS=2",
            "-v", f"{ws}:/workspace:ro",
            "-v", f"{batch_dir}:/batch:ro",
            "-w", "/tmp/work",
            image,
            "bash", "-lc", stage_b_loop,
        ]
        print(f"[Stage B Batch] Running {len(stage_a_ok)} {lang} versions in 1 --network=none container...", file=sys.stderr)
        proc_b = subprocess.run(stage_b_cmd, capture_output=True, text=True, timeout=max(180, (timeout_s + 15) * len(stage_a_ok)))
        combined = proc_b.stdout or ""

    for ver in stage_a_ok:
        blk = extract_delimited_block(combined, f"---ERRATADB_BATCH_VER_BEGIN:{ver}---", f"---ERRATADB_BATCH_VER_END:{ver}---") or ""
        m_rc = re.search(r"^EXIT_CODE=(-?\d+)$", blk, re.MULTILINE)
        m_dt = re.search(r"^RUNTIME_MS=(\d+)$", blk, re.MULTILINE)
        rc = int(m_rc.group(1)) if m_rc else -1
        dt = int(m_dt.group(1)) if m_dt else 0
        timed_out = rc == 124
        stdout_txt = extract_delimited_block(blk, "---BATCH_STDOUT_BEGIN---", "---BATCH_STDOUT_END---") or ""
        stderr_txt = extract_delimited_block(blk, "---BATCH_STDERR_BEGIN---", "---BATCH_STDERR_END---") or ""
        # Strip untrusted script stdout/stderr before extracting container-attested /tmp/work/result.json and PKGS blocks
        wrapper_only_blk = re.sub(
            r"---BATCH_STDOUT_BEGIN---.*?---BATCH_STDOUT_END---",
            "",
            blk,
            flags=re.DOTALL,
        )
        wrapper_only_blk = re.sub(
            r"---BATCH_STDERR_BEGIN---.*?---BATCH_STDERR_END---",
            "",
            wrapper_only_blk,
            flags=re.DOTALL,
        )
        res_block = (
            extract_delimited_block(wrapper_only_blk, RESULT_BEGIN, RESULT_END, json_block=True)
            or extract_delimited_block(stdout_txt, RESULT_BEGIN, RESULT_END, json_block=True)
        )
        pkgs_block = extract_delimited_block(wrapper_only_blk, PKGS_BEGIN, PKGS_END, json_block=True)
        installed_pkgs: dict[str, str] = {}
        if pkgs_block:
            try:
                installed_pkgs = json.loads(pkgs_block)
            except Exception:
                installed_pkgs = {}
        pkg_found, obs_ver = _match_target_package(target_pkg, installed_pkgs)
        parsed_result: dict[str, Any] = {}
        if res_block:
            try:
                parsed_result = json.loads(res_block)
            except Exception:
                parsed_result = {}
        repro_ok, _honesty_reason = evaluate_reproduction_honesty(
            entry=entry,
            parsed_result=parsed_result,
            rc=rc,
            timed_out=timed_out,
            target_pkg_verified=pkg_found,
        )
        rx_obj: dict[str, Any] = {
            "exit_code": rc,
            "runtime_ms": dt,
            "timed_out": timed_out,
            "reproduced": repro_ok,
            "stdout_excerpt": stdout_txt[-4000:],
            "stderr_excerpt": stderr_txt[-2000:],
        }
        for key in ("metric_name", "expected_value", "actual_value", "max_abs_diff", "discrepancy_resolved", "workaround_value", "details"):
            if key in parsed_result:
                rx_obj[key] = parsed_result[key]
        rep: dict[str, Any] = {
            "schema_version": "1.0",
            "entry_id": entry["id"],
            "executed_at": now_iso,
            "execution_mode": "docker_isolated",
            "network_disabled": True,
            "dependency_prep_network": True,
            "mre_execution_network": False,
            "container_image": image,
            "container_image_digest": image_digest,
            "target_package_verified": bool(pkg_found),
            "observed_target_version": obs_ver,
            "installed_packages": installed_pkgs,
            "sandbox_execution_status": "timed_out" if timed_out else ("passed" if rc == 0 else "failed"),
            "stage_a_status": "passed",
            "override_target_version": ver,
            "repro_execution": rx_obj,
            "badge": "pending" if repro_ok else "unreproducible",
        }
        if override_bioc_release:
            rep["override_bioc_release"] = str(override_bioc_release).strip()
        rep["version_classification"] = classify_version_run(rep, entry)
        results_by_ver[ver] = rep

    return results_by_ver


def _extract_target_symbols(entry: dict[str, Any]) -> list[str]:
    """Derive clean candidate function/method/class symbol names from target.component and source_locations."""
    target = entry.get("target") or {}
    raw_texts = [str(target.get("component") or "")]
    for loc in target.get("source_locations") or []:
        s = str(loc or "").strip()
        if "::" in s:
            raw_texts.append(s.split("::", 1)[1])
    symbols: list[str] = []
    seen: set[str] = set()
    # Extract identifiers before '(' or after '::' or '.'
    for txt in raw_texts:
        # Remove parenthesized parameter snippets like "(niter > 1)" after the function name
        head = re.sub(r"\([^)]*\)", " ", txt)
        for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_.]*", head):
            tok = m.group(0).strip(".")
            if not tok or len(tok) < 2:
                continue
            if tok.lower() in {"r", "py", "cpp", "c", "h", "src", "core", "and", "or", "in", "of", "the", "devel", "release", "bioc"}:
                continue
            parts = [p for p in tok.split(".") if p] if "." in tok and not re.match(r"^[a-z]+\.[a-z]+", tok) else [tok]
            for cand in ([tok] + parts):
                if cand and cand not in seen and len(cand) >= 2 and not cand[0].isdigit():
                    seen.add(cand)
                    symbols.append(cand)
    # Also scan summary/workaround for backtick-free helper calls like fitDispWrapper()
    extra_text = " ".join([
        str(entry.get("summary") or ""),
        str((entry.get("workaround") or {}).get("suggested_upstream_fix") or ""),
    ])
    for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_.]{2,48})\s*\(", extra_text):
        cand = m.group(1)
        if cand not in seen and cand not in {"library", "require", "c", "list", "matrix", "data.frame", "as.numeric", "drop", "print", "cat", "sum", "len", "max", "min", "log2", "exp"}:
            seen.add(cand)
            symbols.append(cand)
    return symbols[:12]


def extract_sandbox_source_context(
    entry_dir: Path,
    *,
    env_dir: Path | None = None,
    image: str | None = None,
    rebuild_env: bool = False,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Extract target function bodies, official help/docstrings, C/C++ call refs, and internal callers
    inside a read-only --network=none container from the exact installed target package version.
    """
    cfg = load_config()
    sandbox_cfg = cfg["sandbox"]
    entry_yaml_path = safe_entry_file(entry_dir, "entry.yaml", "entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    repro_cfg = entry["reproduction"]
    env_path = safe_entry_file(entry_dir, repro_cfg["env_file"], "reproduction.env_file")
    env_data = yaml.safe_load(env_path.read_text(encoding="utf-8"))
    lang, packages = validate_env_spec(env_data)
    target_pkg = str((entry.get("target") or {}).get("package") or "").strip()
    symbols = _extract_target_symbols(entry)

    active_image = image or (
        (os.environ.get("ERRATADB_PY_IMAGE", "").strip() or sandbox_cfg["py_image"])
        if lang == "python"
        else (os.environ.get("ERRATADB_R_IMAGE", "").strip() or sandbox_cfg["r_image"])
    )
    img_digest = docker_image_digest(active_image)
    active_env_dir = env_dir or ensure_env_prepared(
        lang=lang,
        packages=packages,
        env_data=env_data,
        image=active_image,
        image_digest=img_digest,
        rebuild_env=rebuild_env,
    )

    if lang == "r":
        introspect_code = r"""
suppressPackageStartupMessages(library(jsonlite))
pkg <- Sys.getenv("ERRATADB_TARGET_PKG")
syms <- fromJSON(Sys.getenv("ERRATADB_TARGET_SYMS"))
if (!is.character(syms)) syms <- as.character(unlist(syms))
out <- list(
  language = "r",
  package = pkg,
  installed_version = as.character(packageVersion(pkg)),
  package_dir = system.file(package = pkg),
  symbols_requested = as.list(syms),
  extracted_functions = list(),
  help_docs = list(),
  internal_callers = list(),
  native_routines = list(),
  errors = list()
)
ns <- tryCatch(asNamespace(pkg), error = function(e) { out$errors[[length(out$errors)+1]] <<- conditionMessage(e); NULL })
if (!is.null(ns)) {
  all_objs <- ls(ns, all.names = TRUE)
  # Match requested symbols + case-insensitive / S4 method fallback
  matched_syms <- character(0)
  for (s in syms) {
    if (exists(s, envir = ns, inherits = FALSE)) {
      matched_syms <- unique(c(matched_syms, s))
    } else {
      hits <- all_objs[tolower(all_objs) == tolower(s)]
      if (length(hits) > 0) matched_syms <- unique(c(matched_syms, hits[1]))
    }
  }
  # Deparse matched functions and discover native .Call/.C/.Fortran references + direct internal helper names
  native_refs <- character(0)
  for (s in matched_syms) {
    obj <- tryCatch(get(s, envir = ns, inherits = FALSE), error = function(e) NULL)
    if (is.null(obj)) next
    txt <- ""
    if (is(obj, "standardGeneric")) {
      ms <- tryCatch(findMethods(obj, where = ns), error = function(e) list())
      parts <- character(0)
      for (sig in names(ms)) {
        body_lines <- deparse(ms[[sig]], width.cutoff = 100L)
        if (length(body_lines) > 350L) body_lines <- c(body_lines[1:350], "# ... truncated ...")
        parts <- c(parts, paste0("# S4 method signature(", sig, ")"), body_lines)
      }
      txt <- paste(parts, collapse = "\n")
    } else if (is.function(obj)) {
      body_lines <- deparse(obj, width.cutoff = 100L)
      if (length(body_lines) > 400L) body_lines <- c(body_lines[1:400], "# ... truncated ...")
      txt <- paste(body_lines, collapse = "\n")
    }
    if (nzchar(txt)) {
      out$extracted_functions[[s]] <- substr(txt, 1L, 24000L)
      m_nat <- regmatches(txt, gregexpr("(\\.Call|\\.C|\\.Fortran)\\s*\\(\\s*['\"]?([A-Za-z0-9_\\.]+)", txt, perl = TRUE))[[1]]
      if (length(m_nat) > 0) native_refs <- unique(c(native_refs, m_nat))
      # Also pull Rcpp C++ wrapper names like _DESeq2_fitDisp
      m_rcpp <- regmatches(txt, gregexpr(paste0("_", pkg, "_[A-Za-z0-9_]+"), txt, perl = TRUE))[[1]]
      if (length(m_rcpp) > 0) native_refs <- unique(c(native_refs, m_rcpp))
      # Follow 1-hop internal calls into RcppExports / C wrappers inside the same namespace
      hop_calls <- unique(gsub("\\s*\\($", "", regmatches(txt, gregexpr("\\b([A-Za-z_][A-Za-z0-9_\\.]{2,45})\\s*\\(", txt, perl = TRUE))[[1]]))
      for (hc in head(hop_calls, 25L)) {
        if (hc %in% matched_syms || !exists(hc, envir = ns, inherits = FALSE)) next
        hobj <- tryCatch(get(hc, envir = ns, inherits = FALSE), error = function(e) NULL)
        if (!is.function(hobj)) next
        htxt <- paste(tryCatch(deparse(hobj, width.cutoff = 100L), error = function(e) character(0)), collapse = "\n")
        if (grepl("\\.(Call|C|Fortran)\\s*\\(", htxt, perl = TRUE)) {
          m_h <- regmatches(htxt, gregexpr("(\\.Call|\\.C|\\.Fortran)\\s*\\(\\s*['\"]?([A-Za-z0-9_\\.]+)", htxt, perl = TRUE))[[1]]
          if (length(m_h) > 0) native_refs <- unique(c(native_refs, m_h))
          m_hr <- regmatches(htxt, gregexpr(paste0("_", pkg, "_[A-Za-z0-9_]+"), htxt, perl = TRUE))[[1]]
          if (length(m_hr) > 0) native_refs <- unique(c(native_refs, m_hr))
        }
      }
    }
    # Official Rd help text
    rd_txt <- tryCatch({
      h <- utils::help(topic = (s), package = (pkg))
      if (length(h) > 0) {
        rd <- utils:::.getHelpFile(h[1])
        con <- textConnection("rd_lines", "w", local = TRUE)
        on.exit(close(con), add = TRUE)
        tools::Rd2txt(rd, out = con, options = list(underline_titles = FALSE))
        paste(rd_lines, collapse = "\n")
      } else ""
    }, error = function(e) "")
    if (nzchar(rd_txt)) {
      out$help_docs[[s]] <- substr(rd_txt, 1L, 8000L)
    }
  }
  out$native_routines <- as.list(unique(native_refs))

  # Internal package caller grep across all functions in namespace
  primary_syms <- matched_syms[seq_len(min(length(matched_syms), 4L))]
  if (length(primary_syms) > 0) {
    for (target_sym in primary_syms) {
      pat <- paste0("(^|[^A-Za-z0-9_\\.])", gsub("([\\^\\$\\.\\|\\(\\)\\[\\]\\*\\+\\?\\\\])", "\\\\\\1", target_sym), "\\s*\\(")
      callers <- list()
      for (fn_name in all_objs) {
        if (fn_name == target_sym) next
        fobj <- tryCatch(get(fn_name, envir = ns, inherits = FALSE), error = function(e) NULL)
        if (is.null(fobj)) next
        lines <- character(0)
        if (is.function(fobj)) {
          lines <- tryCatch(deparse(fobj, width.cutoff = 120L), error = function(e) character(0))
        } else if (is(fobj, "standardGeneric")) {
          ms <- tryCatch(findMethods(fobj, where = ns), error = function(e) list())
          for (sig in names(ms)) {
            lines <- c(lines, tryCatch(deparse(ms[[sig]], width.cutoff = 120L), error = function(e) character(0)))
          }
        }
        if (length(lines) == 0) next
        hits <- grep(pat, lines, perl = TRUE, value = TRUE)
        if (length(hits) > 0) {
          callers[[fn_name]] <- as.list(head(trimws(hits), 8L))
          if (length(callers) >= 30L) break
        }
      }
      out$internal_callers[[target_sym]] <- callers
    }
  }
}
cat("---ERRATADB_CTX_BEGIN---\n")
cat(toJSON(out, auto_unbox = TRUE, null = "null"), "\n")
cat("---ERRATADB_CTX_END---\n")
"""
        cmd_str = "R_LIBS=/env/rlib Rscript -e " + shlex.quote(introspect_code)
    else:
        introspect_code = r"""
import importlib, importlib.metadata, inspect, json, os, pathlib, re

pkg = os.environ["ERRATADB_TARGET_PKG"]
syms = json.loads(os.environ["ERRATADB_TARGET_SYMS"])
mod_name = pkg.replace("-", "_")
out = {
    "language": "python",
    "package": pkg,
    "installed_version": None,
    "package_dir": None,
    "symbols_requested": syms,
    "extracted_functions": {},
    "help_docs": {},
    "internal_callers": {},
    "native_routines": [],
    "errors": [],
}
try:
    out["installed_version"] = importlib.metadata.version(pkg)
except Exception:
    try:
        out["installed_version"] = importlib.metadata.version(mod_name)
    except Exception as exc:
        out["errors"].append(str(exc))

py_files = []
pkg_root = None
try:
    dist = None
    for cand_name in (pkg, mod_name, pkg.lower(), mod_name.lower()):
        try:
            dist = importlib.metadata.distribution(cand_name)
            break
        except importlib.metadata.PackageNotFoundError:
            continue
    if dist is not None:
        out["installed_version"] = out["installed_version"] or dist.version
        dist_files = [
            pathlib.Path(dist.locate_file(f)).resolve()
            for f in (dist.files or [])
            if str(f).endswith(".py") and ".dist-info" not in str(f)
        ]
        py_files = sorted({p for p in dist_files if p.is_file()})
        if py_files:
            pkg_root = pathlib.Path(os.path.commonpath([str(p.parent) for p in py_files]))
            out["package_dir"] = str(pkg_root)
except Exception as exc:
    out["errors"].append(f"metadata {pkg}: {exc}")

if not py_files:
    try:
        mod = importlib.import_module(mod_name)
        mfile = pathlib.Path(inspect.getfile(mod)).resolve()
        if mfile.name == "__init__.py":
            pkg_root = mfile.parent
            py_files = sorted(pkg_root.rglob("*.py"))
        else:
            pkg_root = mfile.parent
            py_files = [mfile]
        out["package_dir"] = str(pkg_root)
    except Exception as exc:
        out["errors"].append(f"import {mod_name}: {exc}")

if py_files and pkg_root:
    file_texts = {}
    for pf in py_files[:200]:
        try:
            rel = pf.relative_to(pkg_root).as_posix()
            file_texts[rel] = pf.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
    for sym in syms[:6]:
        def_pat = re.compile(rf"^(?:[ \t]*)(?:async\s+)?(?:def|class)\s+{re.escape(sym)}\b", re.MULTILINE)
        for rel, txt in file_texts.items():
            m = def_pat.search(txt)
            if not m:
                continue
            lines = txt.splitlines()
            start_idx = txt[:m.start()].count("\n")
            snippet = "\n".join(f"{start_idx + i + 1}: {ln}" for i, ln in enumerate(lines[start_idx : start_idx + 220]))
            out["extracted_functions"][f"{rel}::{sym}"] = snippet[:24000]
            # Extract docstring via AST if available
            try:
                import ast
                tree = ast.parse(txt)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == sym:
                        ds = ast.get_docstring(node)
                        if ds:
                            out["help_docs"][f"{rel}::{sym}"] = ds[:8000]
                        break
            except Exception:
                pass
            break
        call_pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(sym)}\s*\(")
        callers = {}
        for rel, txt in file_texts.items():
            hits = []
            for lineno, ln in enumerate(txt.splitlines(), 1):
                if call_pat.search(ln) and not re.match(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(sym)}\b", ln):
                    hits.append(f"L{lineno}: {ln.strip()}")
            if hits:
                callers[rel] = hits[:10]
                if len(callers) >= 30:
                    break
        out["internal_callers"][sym] = callers

print("---ERRATADB_CTX_BEGIN---")
print(json.dumps(out))
print("---ERRATADB_CTX_END---")
"""
        cmd_str = "/env/venv/bin/python -c " + shlex.quote(introspect_code)

    docker_cmd = [
        "docker", "run", "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--memory=2g",
        "--cpus=2",
        "--pids-limit=128",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m,mode=1777",
        "-e", "HOME=/tmp",
        "-e", "TMPDIR=/tmp",
        "-e", f"ERRATADB_TARGET_PKG={target_pkg}",
        "-e", f"ERRATADB_TARGET_SYMS={json.dumps(symbols)}",
        "-v", f"{active_env_dir}:/env:ro",
        active_image,
        "bash", "-lc", cmd_str,
    ]
    proc = subprocess.run(docker_cmd, capture_output=True, text=True, timeout=60, check=False)
    raw_block = extract_delimited_block(proc.stdout or "", "---ERRATADB_CTX_BEGIN---", "---ERRATADB_CTX_END---")
    if raw_block:
        ctx = json.loads(raw_block)
    else:
        ctx = {
            "language": lang,
            "package": target_pkg,
            "installed_version": None,
            "symbols_requested": symbols,
            "extracted_functions": {},
            "help_docs": {},
            "internal_callers": {},
            "native_routines": [],
            "errors": [f"Context extraction exited {proc.returncode}: {(proc.stderr or '')[-800:]}"],
        }
    ctx["entry_id"] = str(entry["id"])
    ctx["container_image"] = active_image
    ctx["container_image_digest"] = img_digest
    ctx["extracted_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(ctx, indent=2) + "\n", encoding="utf-8")
    return ctx


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute ErrataDB MRE(s) inside isolated --network=none Docker sandboxes.")
    parser.add_argument("entries", nargs="+", help="Path(s) to entry directories (e.g., entries/2026/EDB-2026-0001).")
    parser.add_argument("--update-entry", action="store_true", help="Update verification.badge/verified_at/execution_mode in entry.yaml (holds badge at pending/unreproducible until audited).")
    parser.add_argument("--rebuild-env", action="store_true", help="Force rebuild of Stage A cached dependency environment.")
    parser.add_argument(
        "--override-target-version",
        default=None,
        help="Override ONLY the target package version pin in a temp copy of env.yaml without mutating the source entry.",
    )
    parser.add_argument(
        "--override-bioc-release",
        default=None,
        help="Optional Bioconductor release override (e.g. '3.24') paired with --override-target-version.",
    )
    parser.add_argument(
        "--override-cran-snapshot",
        default=None,
        help="Optional P3M CRAN snapshot override (YYYY-MM-DD or 'latest') paired with --override-target-version.",
    )
    parser.add_argument(
        "--batch-versions",
        default=None,
        help="Comma-separated list of target versions to run together inside 1 Stage A + 1 air-gapped Stage B container.",
    )
    parser.add_argument(
        "--extract-context",
        default=None,
        metavar="OUT_JSON",
        help="After sandbox execution (or standalone with --context-only), extract target function bodies, help/docstrings, and internal package callers from the installed package inside a --network=none container.",
    )
    parser.add_argument(
        "--context-only",
        action="store_true",
        help="Run ONLY sandbox source/help/caller context extraction (requires --extract-context and a single entry).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured execution JSON report(s) to stdout.",
    )
    args = parser.parse_args()

    if args.context_only:
        if len(args.entries) != 1 or not args.extract_context:
            print("ERROR: --context-only requires exactly one entry directory and --extract-context OUT_JSON.", file=sys.stderr)
            return 2
        ctx = extract_sandbox_source_context(
            Path(args.entries[0]),
            rebuild_env=args.rebuild_env,
            out_path=Path(args.extract_context),
        )
        if args.json:
            print(json.dumps(ctx, indent=2))
        return 0

    is_override = any(
        val is not None
        for val in (args.override_target_version, args.override_bioc_release, args.override_cran_snapshot, args.batch_versions)
    )
    if is_override and args.update_entry:
        print("ERROR: --update-entry cannot be combined with --override-* or --batch-versions flags.", file=sys.stderr)
        return 2

    if args.batch_versions is not None:
        if len(args.entries) != 1:
            print("ERROR: --batch-versions accepts exactly one entry directory.", file=sys.stderr)
            return 2
        edir = Path(args.entries[0])
        batch_vers = [v.strip() for v in str(args.batch_versions).split(",") if v.strip()]
        batch_res = execute_entry_version_batch(
            edir,
            batch_vers,
            override_bioc_release=args.override_bioc_release,
            override_cran_snapshot=args.override_cran_snapshot,
            rebuild_env=args.rebuild_env,
        )
        if args.json:
            print(json.dumps(batch_res, indent=2))
        return 0

    reports: list[dict[str, Any]] = []
    failed = 0
    for item in args.entries:
        edir = Path(item)
        try:
            resolve_contained_path(edir, "entry.yaml", must_exist=True, field_name="entry.yaml")
        except Exception as exc:
            print(f"ERROR: Not a valid entry directory ({edir}): {exc}", file=sys.stderr)
            failed += 1
            continue
        rep = execute_entry(
            edir,
            update_entry=args.update_entry,
            rebuild_env=args.rebuild_env,
            override_target_version=args.override_target_version,
            override_bioc_release=args.override_bioc_release,
            override_cran_snapshot=args.override_cran_snapshot,
        )
        if args.extract_context and len(args.entries) == 1:
            try:
                extract_sandbox_source_context(
                    edir,
                    rebuild_env=False,
                    out_path=Path(args.extract_context),
                )
            except Exception as exc:
                print(f"WARNING: sandbox source context extraction failed for {edir}: {exc}", file=sys.stderr)
        reports.append(rep)
        if not is_override and not rep["repro_execution"]["reproduced"]:
            failed += 1

    if args.json:
        payload: Any = reports[0] if len(reports) == 1 else reports
        print(json.dumps(payload, indent=2))

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
