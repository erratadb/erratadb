#!/usr/bin/env python3
"""Multi-version upstream watcher, O(log2 N) backtest bisector, and read-only git-origin tracer.

Dependencies: Python standard library + PyYAML only (uses ``packaging`` when installed, with a
pure-stdlib PEP 440 fallback).

Submodes:
  1. ``--check-latest [entries_root] [--entry-id ID] [--run-sandbox]``
     Polls official free package registry APIs (PyPI JSON, crandb, Bioconductor VIEWS cached in-memory)
     for open / opt-in / unmaintained advisories and identifies newer untested upstream releases.
     With ``--run-sandbox``, invokes ``runner/execute_mre.py --override-target-version <latest>`` and
     updates each advisory's ``version_matrix.yaml``.
  2. ``--backtest <entry_dir> [--max-steps 8] [--dry-run]``
     Deterministic O(log2 N) binary-search version bisection over published historical releases to find
     ``first_affected_version`` and ``fixed_in_version`` while cleanly skipping ``install_unavailable``
     and treating ``api_incompatible`` as a lower boundary (never falsely marking an advisory fixed).
  3. ``--git-origin <entry_dir> [--write]``
     Fast read-only git provenance tracer using ``git clone --filter=blob:none --no-checkout`` into
     a temporary directory under a strict HTTPS host allowlist (github.com, gitlab.com,
     git.bioconductor.org) with git hooks/filters/file-protocol disabled. Always tags results with
     ``evidence_kind: "git_history_hint"`` (distinct from Docker sandbox execution).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

try:
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import InvalidVersion, Version

    HAS_PACKAGING = True
except ImportError:  # pragma: no cover - stdlib fallback path
    HAS_PACKAGING = False
    InvalidSpecifier = ValueError  # type: ignore[misc,assignment]
    InvalidVersion = ValueError  # type: ignore[misc,assignment]
    SpecifierSet = None  # type: ignore[assignment]
    Version = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.path_safety import discover_entry_dirs, resolve_contained_path
from runner.execute_mre import (
    SAFE_BIOC_RELEASE,
    SAFE_CRAN_SNAPSHOT,
    SAFE_PKG_NAME,
    classify_version_run,
)

USER_AGENT = "ErrataDB-VersionWatcher/1.0 (+https://erratadb.org)"

ALLOWED_REGISTRY_HOSTS = frozenset(
    {
        "pypi.org",
        "crandb.r-pkg.org",
        "bioconductor.org",
    }
)
ALLOWED_GIT_HOSTS = frozenset(
    {
        "github.com",
        "gitlab.com",
        "git.bioconductor.org",
    }
)

MAX_HTTP_BYTES_JSON = 10 * 1024 * 1024  # 10 MiB
MAX_HTTP_BYTES_VIEWS = 30 * 1024 * 1024  # 30 MiB
DEFAULT_HTTP_TIMEOUT = 20
DEFAULT_GIT_TIMEOUT = 30
MIN_BIOC_BACKTEST_RELEASE = (3, 17)

# Official Bioconductor 3.x release dates (sourced from https://bioconductor.org/config.yaml)
BIOC_RELEASE_DATES: dict[str, str] = {
    "3.0": "2014-10-14",
    "3.1": "2015-04-17",
    "3.2": "2015-10-14",
    "3.3": "2016-05-04",
    "3.4": "2016-10-18",
    "3.5": "2017-04-25",
    "3.6": "2017-10-31",
    "3.7": "2018-05-01",
    "3.8": "2018-10-31",
    "3.9": "2019-05-03",
    "3.10": "2019-10-30",
    "3.11": "2020-04-28",
    "3.12": "2020-10-28",
    "3.13": "2021-05-20",
    "3.14": "2021-10-27",
    "3.15": "2022-04-27",
    "3.16": "2022-11-02",
    "3.17": "2023-04-26",
    "3.18": "2023-10-25",
    "3.19": "2024-05-01",
    "3.20": "2024-10-30",
    "3.21": "2025-04-16",
    "3.22": "2025-10-30",
    "3.23": "2026-04-29",
    "3.24": "2026-11-26",
}


def infer_bioc_release_for_commit_date(commit_date_iso: str) -> tuple[str, str] | None:
    """Return the first Bioconductor (release, YYYY-MM-DD) shipping on or after an ISO commit date."""
    d = str(commit_date_iso or "").strip()[:10]
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", d):
        return None
    for rel, rel_date in sorted(BIOC_RELEASE_DATES.items(), key=lambda kv: kv[1]):
        if rel_date >= d:
            return rel, rel_date
    return None

SAFE_ENTRY_ID_RE = re.compile(r"^EDB-[0-9]{4}-[0-9]{4}$")
SAFE_SOURCE_PATH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/\-]{0,239}$")
BIOC_RELEASE_BRANCH_RE = re.compile(r"^RELEASE_([0-9]+)_([0-9]+)$")
PEP440_FALLBACK_RE = re.compile(
    r"^\s*(?:(?P<epoch>\d+)!)?"
    r"(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre_l>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pre_n>\d*))?"
    r"(?:(?:-(?P<post_n1>\d+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>\d*)))?"
    r"(?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+[A-Za-z0-9._-]+)?\s*$",
    re.IGNORECASE,
)
LOWER_BOUND_RE = re.compile(r"(>=|>)\s*([vV]?[0-9][0-9A-Za-z._\-+]*)")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# SSRF-safe URL validation & HTTP fetching (stdlib only)
# ---------------------------------------------------------------------------


def validate_safe_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    resolve_dns: bool = True,
) -> tuple[bool, str]:
    """Validate an outbound HTTPS URL strictly against host allowlist, port 443, and public IPs."""
    raw = str(url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00", " ", "\t")):
        return False, "empty or contains disallowed whitespace/control characters"
    if raw.startswith("-"):
        return False, "leading dash disallowed"
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception as exc:
        return False, f"malformed URL: {exc}"
    if parsed.scheme.lower() != "https":
        return False, f"disallowed scheme '{parsed.scheme}' (only https allowed)"
    if parsed.username or parsed.password:
        return False, "embedded URL credentials disallowed"
    if not parsed.hostname:
        return False, "missing hostname"
    if parsed.port is not None and parsed.port != 443:
        return False, f"disallowed port {parsed.port} (only 443 allowed)"
    host = parsed.hostname.lower().rstrip(".")
    if host not in allowed_hosts:
        return False, f"host '{host}' not in allowlist ({sorted(allowed_hosts)})"
    if not resolve_dns:
        return True, "ok"
    try:
        addrs = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except Exception as exc:
        return False, f"DNS resolution failed for '{host}': {exc}"
    if not addrs:
        return False, f"empty DNS resolution for '{host}'"
    for _, _, _, _, sockaddr in addrs:
        ip = ipaddress.ip_address(sockaddr[0])
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False, f"disallowed non-public IP {ip} for '{host}'"
    return True, "ok"


def validate_safe_git_repo_url(repo_url: str, *, resolve_dns: bool = True) -> tuple[bool, str]:
    """Strictly validate a read-only HTTPS git repository URL against ALLOWED_GIT_HOSTS."""
    ok, reason = validate_safe_https_url(repo_url, allowed_hosts=ALLOWED_GIT_HOSTS, resolve_dns=resolve_dns)
    if not ok:
        return False, reason
    parsed = urllib.parse.urlparse(repo_url.strip())
    if parsed.query or parsed.fragment:
        return False, "git repository URL must not include query parameters or fragments"
    path_parts = [p for p in parsed.path.split("/") if p]
    if len(path_parts) < 2:
        return False, f"git repository URL path must include owner/repo: {parsed.path!r}"
    for part in path_parts:
        if part in (".", "..") or not re.match(r"^[A-Za-z0-9._\-]+$", part):
            return False, f"unsafe path segment in git repository URL: {part!r}"
    return True, "ok"


def _make_safe_redirect_handler(allowed_hosts: frozenset[str]) -> type[urllib.request.HTTPRedirectHandler]:
    class _SafeHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
        max_redirections = 3

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            resolved = urllib.parse.urljoin(req.full_url, newurl)
            ok, reason = validate_safe_https_url(resolved, allowed_hosts=allowed_hosts, resolve_dns=True)
            if not ok:
                raise urllib.error.URLError(f"Blocked unsafe redirect to {resolved}: {reason}")
            return super().redirect_request(req, fp, code, msg, headers, resolved)

    return _SafeHTTPSRedirectHandler


def safe_http_get_text(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_REGISTRY_HOSTS,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
    max_bytes: int = MAX_HTTP_BYTES_JSON,
    accept: str = "application/json, text/plain;q=0.9",
) -> str:
    """Perform an SSRF-safe HTTPS GET with redirect validation and strict byte cap."""
    ok, reason = validate_safe_https_url(url, allowed_hosts=allowed_hosts, resolve_dns=True)
    if not ok:
        raise ValueError(f"Blocked unsafe URL {url!r}: {reason}")
    opener = urllib.request.build_opener(_make_safe_redirect_handler(allowed_hosts))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            ok_final, reason_final = validate_safe_https_url(final_url, allowed_hosts=allowed_hosts, resolve_dns=True)
            if not ok_final:
                raise RuntimeError(f"Blocked unsafe final URL {final_url!r}: {reason_final}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError(f"Response from {url} exceeded {max_bytes} byte limit")
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc


# ---------------------------------------------------------------------------
# Version parsing & comparison (PEP 440 via packaging or stdlib fallback + R)
# ---------------------------------------------------------------------------


def parse_r_version(ver: str) -> tuple[int, ...]:
    cleaned = str(ver).strip().lstrip("vV")
    parts = [p for p in re.split(r"[.\-]", cleaned) if p != ""]
    nums: list[int] = []
    for p in parts:
        m = re.match(r"^(\d+)", p)
        if not m:
            raise ValueError(f"Invalid R version component {p!r} in {ver!r}")
        nums.append(int(m.group(1)))
    if not nums:
        raise ValueError(f"Empty R version: {ver!r}")
    return tuple(nums)


def _fallback_pep440_key(ver: str) -> tuple[int, tuple[int, ...], int, int, int, int, int]:
    """Pure-stdlib PEP 440 sort key fallback when `packaging` is unavailable."""
    m = PEP440_FALLBACK_RE.match(str(ver).strip())
    if not m:
        raise ValueError(f"Invalid PEP 440 version: {ver!r}")
    epoch = int(m.group("epoch") or 0)
    release = tuple(int(x) for x in m.group("release").split("."))
    # Strip trailing zeros for canonical numeric comparison (1.0 == 1.0.0)
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    pre_l = (m.group("pre_l") or "").lower()
    pre_n = int(m.group("pre_n") or 0) if pre_l else 0
    post_l = m.group("post_l") or m.group("post_n1")
    post_n = int(m.group("post_n1") or m.group("post_n2") or 0) if post_l else -1
    dev_l = (m.group("dev_l") or "").lower()
    dev_n = int(m.group("dev_n") or 0) if dev_l else 0

    # Stage order: dev-only (-2) < pre (-1) < final (0) < post (+1)
    if pre_l:
        pre_map = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}
        stage = -1
        pre_rank = pre_map.get(pre_l, 2)
    elif dev_l and not post_l:
        stage = -2
        pre_rank = 0
    elif post_l:
        stage = 1
        pre_rank = 0
    else:
        stage = 0
        pre_rank = 0
    dev_flag = 0 if dev_l else 1
    return (epoch, release, stage, pre_rank, pre_n, post_n, dev_flag if not dev_l else dev_n)


def is_pep440_prerelease(ver: str) -> bool:
    s = str(ver).strip()
    if HAS_PACKAGING and Version is not None:
        try:
            v = Version(s)
            return bool(v.is_prerelease or v.is_devrelease)
        except InvalidVersion:
            return True
    m = PEP440_FALLBACK_RE.match(s)
    if not m:
        return True
    return bool(m.group("pre_l") or m.group("dev_l"))


def is_valid_pep440(ver: str) -> bool:
    s = str(ver).strip()
    if HAS_PACKAGING and Version is not None:
        try:
            Version(s)
            return True
        except InvalidVersion:
            return False
    return PEP440_FALLBACK_RE.match(s) is not None


def compare_versions(a: str, b: str, ecosystem: str) -> int:
    eco = str(ecosystem or "").strip().lower()
    if eco in ("cran", "bioconductor"):
        ta = parse_r_version(a)
        tb = parse_r_version(b)
        maxlen = max(len(ta), len(tb))
        pa = ta + (0,) * (maxlen - len(ta))
        pb = tb + (0,) * (maxlen - len(tb))
        return -1 if pa < pb else (1 if pa > pb else 0)
    if HAS_PACKAGING and Version is not None:
        try:
            va = Version(str(a).strip().lstrip("vV"))
            vb = Version(str(b).strip().lstrip("vV"))
            return -1 if va < vb else (1 if va > vb else 0)
        except InvalidVersion:
            pass
    ka = _fallback_pep440_key(str(a).strip().lstrip("vV"))
    kb = _fallback_pep440_key(str(b).strip().lstrip("vV"))
    return -1 if ka < kb else (1 if ka > kb else 0)


def version_sort_key(ver: str, ecosystem: str) -> Any:
    eco = str(ecosystem or "").strip().lower()
    if eco in ("cran", "bioconductor"):
        try:
            return (0, parse_r_version(ver))
        except ValueError:
            return (1, (str(ver),))
    if HAS_PACKAGING and Version is not None:
        try:
            return (0, Version(str(ver).strip().lstrip("vV")))
        except InvalidVersion:
            return (1, str(ver))
    try:
        return (0, _fallback_pep440_key(str(ver).strip().lstrip("vV")))
    except ValueError:
        return (1, str(ver))


def _requires_python_compatible(requires_python: str | None, runtime_python: str) -> bool:
    if not requires_python or not str(requires_python).strip():
        return True
    spec_s = str(requires_python).strip()
    if HAS_PACKAGING and Version is not None and SpecifierSet is not None:
        try:
            return Version(runtime_python) in SpecifierSet(spec_s)
        except (InvalidVersion, InvalidSpecifier):
            return True
    # Pure-stdlib fallback for simple comma-separated >=, <=, >, <, == clauses
    try:
        cur = parse_r_version(runtime_python)
        for part in spec_s.split(","):
            m = re.match(r"^\s*(==|!=|<=|>=|<|>)\s*([0-9]+(?:\.[0-9]+)*)", part)
            if not m:
                continue
            op, bound = m.group(1), m.group(2)
            b = parse_r_version(bound)
            maxlen = max(len(cur), len(b))
            pa = cur + (0,) * (maxlen - len(cur))
            pb = b + (0,) * (maxlen - len(b))
            if op == ">=" and not (pa >= pb):
                return False
            if op == ">" and not (pa > pb):
                return False
            if op == "<=" and not (pa <= pb):
                return False
            if op == "<" and not (pa < pb):
                return False
            if op == "==" and not (pa == pb):
                return False
            if op == "!=" and not (pa != pb):
                return False
        return True
    except ValueError:
        return True


def _wheel_compatible_with_linux_python(file_info: dict[str, Any], runtime_python: str = "3.12") -> bool:
    if file_info.get("yanked") is True:
        return False
    if file_info.get("packagetype") != "bdist_wheel":
        return False
    if not _requires_python_compatible(file_info.get("requires_python"), runtime_python):
        return False
    fname = str(file_info.get("filename") or "")
    if not fname.endswith(".whl"):
        return False
    parts = fname[:-4].split("-")
    if len(parts) < 5:
        return False
    py_tag, abi_tag, plat_tag = parts[-3], parts[-2], parts[-1]

    # Platform check: pure-python `any` or Linux x86_64 manylinux wheels (never arm64/aarch64 on x86_64 sandbox)
    plats = plat_tag.split(".")
    plat_ok = any(
        p == "any" or p == "linux_x86_64" or ("manylinux" in p and "x86_64" in p)
        for p in plats
    )
    if not plat_ok:
        return False

    # Python tag check
    rt_nums = parse_r_version(runtime_python)
    rt_major = rt_nums[0] if len(rt_nums) >= 1 else 3
    rt_minor = rt_nums[1] if len(rt_nums) >= 2 else 12
    cp_exact = f"cp{rt_major}{rt_minor}"
    py_exact = f"py{rt_major}{rt_minor}"
    py_tags = py_tag.split(".")
    abis = abi_tag.split(".")
    if f"py{rt_major}" in py_tags or py_exact in py_tags or cp_exact in py_tags:
        return True
    if "abi3" in abis:
        for t in py_tags:
            m = re.match(rf"^cp{rt_major}(\d+)$", t)
            if m and int(m.group(1)) <= rt_minor:
                return True
    return False


# ---------------------------------------------------------------------------
# DCF parser for Bioconductor VIEWS
# ---------------------------------------------------------------------------


def parse_bioc_views(views_text: str) -> dict[str, dict[str, str]]:
    """Parse a Bioconductor DCF `VIEWS` index into `{package_lower: field_dict}`."""
    packages: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    last_key: str | None = None

    def _flush() -> None:
        nonlocal current, last_key
        pkg = current.get("Package", "").strip()
        if pkg:
            packages[pkg.lower()] = current
        current = {}
        last_key = None

    for raw_line in views_text.splitlines():
        if not raw_line.strip():
            _flush()
            continue
        if raw_line[0] in (" ", "\t") and last_key is not None:
            current[last_key] = f"{current[last_key]} {raw_line.strip()}".strip()
            continue
        if ":" in raw_line:
            key, val = raw_line.split(":", 1)
            key = key.strip()
            current[key] = val.strip()
            last_key = key
    _flush()
    return packages


def extract_bioc_release_from_views(views_map: dict[str, dict[str, str]]) -> str | None:
    """Infer current Bioconductor release string (e.g. '3.24') from `git_branch: RELEASE_3_24`."""
    for entry in views_map.values():
        branch = str(entry.get("git_branch") or "").strip()
        m = BIOC_RELEASE_BRANCH_RE.match(branch)
        if m:
            return f"{m.group(1)}.{m.group(2)}"
    return None


# ---------------------------------------------------------------------------
# Cached Registry Client (injectable http_get for deterministic unit tests)
# ---------------------------------------------------------------------------


class RegistryClient:
    """In-memory cached client for PyPI, CRAN (crandb), and Bioconductor VIEWS."""

    def __init__(
        self,
        *,
        http_get: Callable[[str, int], str] | None = None,
        timeout: int = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self._http_get = http_get
        self._timeout = timeout
        self._pypi_cache: dict[str, dict[str, Any]] = {}
        self._cran_latest_cache: dict[str, dict[str, Any]] = {}
        self._cran_all_cache: dict[str, dict[str, Any]] = {}
        self._bioc_views_cache: dict[str, dict[str, dict[str, str]]] = {}
        self.http_request_count = 0

    def _fetch(self, url: str, *, max_bytes: int = MAX_HTTP_BYTES_JSON) -> str:
        if self._http_get is not None:
            self.http_request_count += 1
            return self._http_get(url, max_bytes)
        # 24h persistent disk cache for registry metadata (VIEWS, CRAN/PyPI JSON) to avoid hammering upstream servers
        cache_file: Path | None = None
        if os.environ.get("ERRATADB_DISABLE_HTTP_CACHE", "").strip() != "1":
            try:
                from runner.execute_mre import resolve_pkg_cache_dir
                http_cache_dir = resolve_pkg_cache_dir() / "http"
                http_cache_dir.mkdir(parents=True, exist_ok=True)
                key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
                cache_file = http_cache_dir / f"{key}.txt"
                ttl_s = int(os.environ.get("ERRATADB_HTTP_CACHE_TTL_SECONDS", "86400"))
                if cache_file.is_file() and (datetime.now(timezone.utc).timestamp() - cache_file.stat().st_mtime) < ttl_s:
                    return cache_file.read_text(encoding="utf-8")
            except Exception:
                cache_file = None
        self.http_request_count += 1
        text = safe_http_get_text(
            url,
            allowed_hosts=ALLOWED_REGISTRY_HOSTS,
            timeout=self._timeout,
            max_bytes=max_bytes,
        )
        if cache_file is not None:
            try:
                tmp_c = cache_file.with_suffix(".tmp")
                tmp_c.write_text(text, encoding="utf-8")
                tmp_c.replace(cache_file)
            except Exception:
                pass
        return text

    def _validate_pkg(self, package: str) -> str:
        pkg = str(package or "").strip()
        if not pkg or not SAFE_PKG_NAME.match(pkg):
            raise ValueError(f"Unsafe package name: {package!r}")
        return pkg

    # -- PyPI --

    def get_pypi_json(self, package: str) -> dict[str, Any]:
        pkg = self._validate_pkg(package)
        key = pkg.lower()
        if key not in self._pypi_cache:
            url = f"https://pypi.org/pypi/{urllib.parse.quote(pkg, safe='')}/json"
            self._pypi_cache[key] = json.loads(self._fetch(url, max_bytes=MAX_HTTP_BYTES_JSON))
        return self._pypi_cache[key]

    def get_pypi_latest_stable(self, package: str) -> str | None:
        data = self.get_pypi_json(package)
        releases = data.get("releases") or {}
        candidates: list[str] = []
        for ver, files in releases.items():
            if not isinstance(files, list) or not files:
                continue
            if all(isinstance(f, dict) and f.get("yanked") is True for f in files):
                continue
            if not is_valid_pep440(ver) or is_pep440_prerelease(ver):
                continue
            candidates.append(str(ver))
        if candidates:
            candidates.sort(key=lambda v: version_sort_key(v, "pypi"))
            return candidates[-1]
        info_ver = str((data.get("info") or {}).get("version") or "").strip()
        if info_ver and is_valid_pep440(info_ver) and not is_pep440_prerelease(info_ver):
            return info_ver
        return None

    def get_pypi_compatible_releases(self, package: str, *, runtime_python: str = "3.12") -> list[dict[str, Any]]:
        data = self.get_pypi_json(package)
        releases = data.get("releases") or {}
        out: list[dict[str, Any]] = []
        for ver, files in releases.items():
            if not isinstance(files, list) or not files:
                continue
            if not is_valid_pep440(ver) or is_pep440_prerelease(ver):
                continue
            if any(
                isinstance(f, dict) and _wheel_compatible_with_linux_python(f, runtime_python=runtime_python)
                for f in files
            ):
                out.append({"version": str(ver)})
        out.sort(key=lambda item: version_sort_key(item["version"], "pypi"))
        return out

    # -- CRAN --

    def get_cran_latest(self, package: str) -> dict[str, Any]:
        pkg = self._validate_pkg(package)
        key = pkg.lower()
        if key not in self._cran_latest_cache:
            url = f"https://crandb.r-pkg.org/{urllib.parse.quote(pkg, safe='')}"
            self._cran_latest_cache[key] = json.loads(self._fetch(url, max_bytes=MAX_HTTP_BYTES_JSON))
        return self._cran_latest_cache[key]

    def get_cran_history(self, package: str) -> list[dict[str, Any]]:
        pkg = self._validate_pkg(package)
        key = pkg.lower()
        if key not in self._cran_all_cache:
            url = f"https://crandb.r-pkg.org/{urllib.parse.quote(pkg, safe='')}/all"
            self._cran_all_cache[key] = json.loads(self._fetch(url, max_bytes=MAX_HTTP_BYTES_JSON))
        data = self._cran_all_cache[key]
        versions_map = data.get("versions") or {}
        timeline = data.get("timeline") or {}
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out: list[dict[str, Any]] = []
        for ver in versions_map.keys():
            ver_s = str(ver).strip()
            try:
                parse_r_version(ver_s)
            except ValueError:
                continue
            item: dict[str, Any] = {"version": ver_s}
            pub_raw = str(timeline.get(ver_s) or "").strip()
            if len(pub_raw) >= 10 and SAFE_CRAN_SNAPSHOT.match(pub_raw[:10]):
                try:
                    dt = datetime.strptime(pub_raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    # Add 7 days so P3M binary snapshot includes the published release, clamped to today
                    snap_dt = min(dt + timedelta(days=7), datetime.now(timezone.utc))
                    item["cran_snapshot"] = min(snap_dt.strftime("%Y-%m-%d"), today_str)
                except ValueError:
                    pass
            out.append(item)
        out.sort(key=lambda item: version_sort_key(item["version"], "cran"))
        return out

    # -- Bioconductor --

    def get_bioc_views(self, channel: str = "release") -> dict[str, dict[str, str]]:
        ch = str(channel).strip()
        if ch not in ("release", "devel") and not SAFE_BIOC_RELEASE.match(ch):
            raise ValueError(f"Invalid Bioconductor VIEWS channel: {channel!r}")
        if ch not in self._bioc_views_cache:
            url = f"https://bioconductor.org/packages/{ch}/bioc/VIEWS"
            raw = self._fetch(url, max_bytes=MAX_HTTP_BYTES_VIEWS)
            self._bioc_views_cache[ch] = parse_bioc_views(raw)
        return self._bioc_views_cache[ch]

    def get_bioc_latest(self, package: str) -> dict[str, Any]:
        pkg = self._validate_pkg(package)
        rel_views = self.get_bioc_views("release")
        dev_views = self.get_bioc_views("devel")
        rel_entry = rel_views.get(pkg.lower())
        dev_entry = dev_views.get(pkg.lower())
        bioc_rel = None
        if rel_entry and rel_entry.get("git_branch"):
            m = BIOC_RELEASE_BRANCH_RE.match(rel_entry["git_branch"].strip())
            if m:
                bioc_rel = f"{m.group(1)}.{m.group(2)}"
        if not bioc_rel:
            bioc_rel = extract_bioc_release_from_views(rel_views)
        devel_bioc_rel: str | None = None
        if bioc_rel and SAFE_BIOC_RELEASE.match(bioc_rel):
            try:
                b_maj, b_min = parse_r_version(bioc_rel)[:2]
                devel_bioc_rel = f"{b_maj}.{b_min + 1}"
            except ValueError:
                devel_bioc_rel = None
        return {
            "version": rel_entry.get("Version") if rel_entry else None,
            "bioc_release": bioc_rel,
            "devel_version": dev_entry.get("Version") if dev_entry else None,
            "devel_bioc_release": devel_bioc_rel,
            "git_url": (rel_entry or dev_entry or {}).get("git_url"),
        }

    def get_bioc_history(self, package: str, *, min_release: str = "3.17") -> list[dict[str, Any]]:
        pkg = self._validate_pkg(package)
        rel_views = self.get_bioc_views("release")
        latest_rel = extract_bioc_release_from_views(rel_views) or "3.24"
        min_maj, min_min = parse_r_version(min_release)[:2]
        max_maj, max_min = parse_r_version(latest_rel)[:2]
        releases_seq: list[str] = []
        if min_maj == max_maj:
            for minor in range(min_min, max_min + 1):
                releases_seq.append(f"{min_maj}.{minor}")
        else:
            releases_seq.append(latest_rel)

        by_version: dict[str, dict[str, Any]] = {}
        for rel in releases_seq:
            try:
                vmap = rel_views if rel == latest_rel else self.get_bioc_views(rel)
            except Exception as exc:
                print(f"WARNING: Skipping Bioconductor {rel} VIEWS lookup ({exc})", file=sys.stderr)
                continue
            rec = vmap.get(pkg.lower())
            if not rec or not rec.get("Version"):
                continue
            ver = str(rec["Version"]).strip()
            item: dict[str, Any] = {"version": ver, "bioc_release": rel}
            if rel in BIOC_RELEASE_DATES:
                item["released_at"] = BIOC_RELEASE_DATES[rel]
            by_version[ver] = item

        out = list(by_version.values())
        out.sort(key=lambda item: version_sort_key(item["version"], "bioconductor"))
        return out


# ---------------------------------------------------------------------------
# Version matrix persistence & range updates
# ---------------------------------------------------------------------------


def _normalize_scalar_value(val: Any) -> int | float | str | bool | None:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if math.isfinite(val):
            return val
        return str(val)
    if isinstance(val, str):
        return val[:500]
    return str(val)[:500]


def _attach_repro_extras(rec: dict[str, Any], repro: dict[str, Any]) -> None:
    metric_name = str(repro.get("metric_name") or "").strip()
    if metric_name:
        rec["metric_name"] = metric_name[:120]
    max_diff = repro.get("max_abs_diff")
    if isinstance(max_diff, (int, float)) and not isinstance(max_diff, bool) and math.isfinite(float(max_diff)):
        rec["max_abs_diff"] = float(max_diff)
    if "workaround_value" in repro and repro.get("workaround_value") is not None:
        rec["workaround_value"] = _normalize_scalar_value(repro.get("workaround_value"))
    if isinstance(repro.get("discrepancy_resolved"), bool):
        rec["discrepancy_resolved"] = repro["discrepancy_resolved"]
    details = repro.get("details")
    beh_changed = repro.get("behavior_changed")
    beh_summary = repro.get("behavior_change_summary")
    if isinstance(details, dict):
        sig_note = details.get("significance_note") or details.get("figure_note")
        if isinstance(sig_note, str) and sig_note.strip():
            rec["significance_note"] = sig_note.strip()[:1000]
        if beh_changed is None and isinstance(details.get("behavior_changed"), bool):
            beh_changed = details.get("behavior_changed")
        if not beh_summary and isinstance(details.get("behavior_change_summary"), str):
            beh_summary = details.get("behavior_change_summary")
        raw_examples = details.get("examples")
        if isinstance(raw_examples, list):
            cleaned_examples = [dict(item) for item in raw_examples if isinstance(item, dict)][:12]
            if cleaned_examples:
                rec["examples"] = cleaned_examples
        if isinstance(details.get("opt_in_fix_available"), bool) and details.get("opt_in_fix_available"):
            rec["opt_in_fix_available"] = True
            opt_arg = details.get("opt_in_fix_arg")
            if isinstance(opt_arg, str) and opt_arg.strip():
                rec["opt_in_fix_arg"] = opt_arg.strip()[:120]
    if isinstance(beh_changed, bool) and beh_changed:
        rec["behavior_changed"] = True
    if isinstance(beh_summary, str) and beh_summary.strip():
        rec["behavior_change_summary"] = beh_summary.strip()[:240]


def _anchor_examples_to_baseline(
    examples: list[dict[str, Any]],
    baseline_examples: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Anchor behavior_changed example expected_* fields to the original patched baseline reference."""
    if not examples or not baseline_examples:
        return examples

    def _find_base(ex: dict[str, Any]) -> dict[str, Any] | None:
        for b in baseline_examples:
            if not isinstance(b, dict):
                continue
            if ex.get("id") and b.get("id") and str(ex["id"]) == str(b["id"]):
                return b
            if ex.get("gene") and b.get("gene") and str(ex["gene"]) == str(b["gene"]):
                return b
            if ex.get("label") and b.get("label") and str(ex["label"]) == str(b["label"]):
                return b
        return None

    anchored: list[dict[str, Any]] = []
    for ex in examples:
        if not isinstance(ex, dict):
            continue
        out_ex = dict(ex)
        base_ex = _find_base(ex)
        if base_ex:
            for exp_key in (
                "expected_lfc",
                "expected_value",
                "expected_svalue",
                "expected_lfc1_svalue",
                "expected_normal_lfc1_pvalue",
            ):
                if exp_key in base_ex and base_ex[exp_key] is not None:
                    out_ex[exp_key] = base_ex[exp_key]
        anchored.append(out_ex)
    return anchored


def _detect_expected_value_drift(
    new_rec: dict[str, Any],
    existing_tested_versions: list[dict[str, Any]],
) -> bool:
    """Detect material shift in baseline expected_value when a run transitions to not_reproduced.

    If prior reproduced rows report a consistent numeric expected_value (e.g. 1.87 on EDB-2026-0001)
    and a new not_reproduced row shifts expected_value materially (e.g. 0.0096 after feature removal),
    automatically flag behavior_changed=True AND anchor expected_value + examples[].expected_* back
    to the original patched baseline reference rather than comparing the new build against itself.
    """
    if new_rec.get("status") != "not_reproduced":
        return False
    new_exp = new_rec.get("expected_value")
    if not isinstance(new_exp, (int, float)) or isinstance(new_exp, bool) or not math.isfinite(float(new_exp)):
        return False
    prior_exps: list[float] = []
    baseline_row: dict[str, Any] | None = None
    for row in existing_tested_versions or []:
        if not isinstance(row, dict) or row.get("status") != "reproduced":
            continue
        ev = row.get("expected_value")
        if isinstance(ev, (int, float)) and not isinstance(ev, bool) and math.isfinite(float(ev)):
            prior_exps.append(float(ev))
        if isinstance(row.get("examples"), list) and row.get("examples"):
            if baseline_row is None or row.get("method") == "sandbox_docker":
                baseline_row = row
    if not prior_exps:
        return False
    prior_exps.sort()
    base_exp = prior_exps[len(prior_exps) // 2]
    new_f = float(new_exp)
    tol = max(1e-6, 0.10 * abs(base_exp))
    if abs(new_f - base_exp) <= tol:
        return False
    new_rec["behavior_changed"] = True
    new_rec["expected_value"] = base_exp
    new_rec["discrepancy_resolved"] = False
    new_rec.pop("workaround_value", None)
    act = new_rec.get("actual_value")
    if isinstance(act, (int, float)) and not isinstance(act, bool) and math.isfinite(float(act)):
        new_rec["max_abs_diff"] = round(abs(float(act) - base_exp), 6)
    if baseline_row and isinstance(new_rec.get("examples"), list):
        new_rec["examples"] = _anchor_examples_to_baseline(
            new_rec["examples"],
            list(baseline_row.get("examples") or []),
        )
    if not new_rec.get("behavior_change_summary"):
        new_rec["behavior_change_summary"] = (
            f"Upstream behaviour changed: outputs shifted from prior patched reference ({base_exp:g} -> {new_f:g}; confirm feature removal vs fix)."
        )[:240]
    return True


def _extract_env_target_version(entry_dir: Path, entry: dict[str, Any]) -> str | None:
    env_file = str((entry.get("reproduction") or {}).get("env_file") or "env.yaml")
    env_path = resolve_contained_path(entry_dir, env_file, must_exist=False, field_name="reproduction.env_file")
    if not env_path.is_file():
        return None
    env_data = yaml.safe_load(env_path.read_text(encoding="utf-8")) or {}
    pkgs = env_data.get("packages") or {}
    target_pkg = str((entry.get("target") or {}).get("package") or "").strip()
    norm_target = re.sub(r"[-_.]+", "", target_pkg.lower())
    for k, v in pkgs.items():
        ks = str(k).strip().lower()
        if ks == target_pkg.lower() or re.sub(r"[-_.]+", "", ks) == norm_target:
            vs = str(v).strip()
            return vs[2:].strip() if vs.startswith("==") else vs
    return None


def _seed_baseline_matrix(entry_dir: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Build a baseline version_matrix dict strictly from committed verification.json evidence.

    Never fabricates a ``sandbox_docker`` record from an unexecuted ``env.yaml`` pin when
    ``verification.json`` is missing or invalid.
    """
    entry_id = str(entry["id"])
    ecosystem = str((entry.get("target") or {}).get("ecosystem") or "").strip().lower()
    report_file = str((entry.get("verification") or {}).get("report_file") or "verification.json")
    verif_path = resolve_contained_path(entry_dir, report_file, must_exist=False, field_name="verification.report_file")
    verif: dict[str, Any] = {}
    if verif_path.is_file():
        try:
            parsed = json.loads(verif_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                verif = parsed
        except json.JSONDecodeError:
            verif = {}

    tested: list[dict[str, Any]] = []
    if verif and verif.get("target_package_verified") is True and isinstance(verif.get("repro_execution"), dict):
        obs_ver = str(verif.get("observed_target_version") or "").strip()
        checked_at = str(verif.get("executed_at") or "").strip()
        if obs_ver and checked_at:
            repro = verif["repro_execution"]
            status = classify_version_run(verif, entry)
            rec: dict[str, Any] = {
                "version": obs_ver,
                "ecosystem": ecosystem,
                "status": status,
                "checked_at": checked_at,
                "method": "sandbox_docker",
            }
            if ecosystem == "bioconductor":
                env_rel = str((entry.get("reproduction") or {}).get("env_file") or "env.yaml")
                try:
                    ep = resolve_contained_path(entry_dir, env_rel, must_exist=False, field_name="reproduction.env_file")
                    if ep.is_file():
                        ed = yaml.safe_load(ep.read_text(encoding="utf-8")) or {}
                        b_rel = str(ed.get("bioconductor_release") or "").strip()
                        if b_rel and SAFE_BIOC_RELEASE.match(b_rel):
                            rec["bioc_release"] = b_rel
                            if b_rel in BIOC_RELEASE_DATES:
                                rec["released_at"] = BIOC_RELEASE_DATES[b_rel]
                except Exception:
                    pass
            if "expected_value" in repro and repro.get("expected_value") is not None:
                rec["expected_value"] = _normalize_scalar_value(repro.get("expected_value"))
            if "actual_value" in repro and repro.get("actual_value") is not None:
                rec["actual_value"] = _normalize_scalar_value(repro.get("actual_value"))
            _attach_repro_extras(rec, repro)
            c_img = str(verif.get("container_image") or "").strip()
            if c_img:
                rec["container_image"] = c_img[:200]
            tested.append(rec)

    maintainer_status = str((entry.get("maintainer_status") or {}).get("status") or "").strip()
    default_affected = bool((entry.get("target") or {}).get("default_affected_in_latest", False))
    open_ended = (maintainer_status != "patched_in_release") or default_affected
    existing_ranges = list((entry.get("target") or {}).get("affected_version_ranges") or [])

    doc: dict[str, Any] = {
        "schema_version": "1.0",
        "entry_id": entry_id,
        "tested_versions": tested,
    }
    if open_ended:
        doc["open_ended_until_fixed"] = True
    if existing_ranges:
        doc["effective_affected_ranges"] = [str(r).strip() for r in existing_ranges if str(r).strip()]
    return doc


def load_or_init_version_matrix(entry_dir: Path, entry: dict[str, Any]) -> dict[str, Any]:
    vm_path = resolve_contained_path(entry_dir, "version_matrix.yaml", must_exist=False, field_name="version_matrix.yaml")
    if vm_path.is_file():
        loaded = yaml.safe_load(vm_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            doc = dict(loaded)
            doc.setdefault("schema_version", "1.0")
            doc["entry_id"] = str(entry["id"])
            doc["tested_versions"] = list(doc.get("tested_versions") or [])
            return doc
    return _seed_baseline_matrix(entry_dir, entry)


def _extract_existing_lower_bound(ranges: list[str] | None) -> str | None:
    if not ranges or len(ranges) != 1:
        return None
    clause = str(ranges[0]).strip()
    if clause == "*":
        return None
    m = LOWER_BOUND_RE.search(clause)
    if m:
        return f"{m.group(1)}{m.group(2)}"
    return None


def _tighten_single_clause(
    clause: str,
    *,
    ecosystem: str,
    first_affected_version: str | None,
    fixed_in_version: str | None,
    open_ended: bool,
    preserve_upper_bounds: set[str] | None = None,
) -> str:
    parts = [p.strip() for p in clause.split(",") if p.strip() and p.strip() != "*"]
    lower_part: str | None = None
    upper_part: str | None = None
    other_parts: list[str] = []

    for part in parts:
        m = re.match(r"^(===|==|!=|<=|>=|~=|<|>)\s*([vV]?[0-9][0-9A-Za-z._\-+!*]*)$", part)
        if not m:
            other_parts.append(part)
            continue
        op, bound = m.group(1), m.group(2)
        if op in (">=", ">"):
            lower_part = f"{op}{bound}"
        elif op in ("<=", "<"):
            upper_part = f"{op}{bound}"
        else:
            other_parts.append(f"{op}{bound}")

    if first_affected_version:
        if lower_part is None:
            lower_part = f">={first_affected_version}"
        else:
            m_low = LOWER_BOUND_RE.match(lower_part)
            if m_low:
                try:
                    if compare_versions(first_affected_version, m_low.group(2), ecosystem) > 0:
                        lower_part = f">={first_affected_version}"
                except ValueError:
                    pass

    if fixed_in_version:
        # Preserve disjoint higher-branch clauses (e.g., Bioconductor odd-minor devel >=4.1.0, <4.1.2
        # alongside release <4.0.1): clamping upper_part to <fixed_in_version when lower >= fixed_in_version
        # would create an empty/inverted interval.
        lower_at_or_above_fix = False
        if lower_part:
            m_low_fix = LOWER_BOUND_RE.match(lower_part)
            if m_low_fix:
                try:
                    if compare_versions(m_low_fix.group(2), fixed_in_version, ecosystem) >= 0:
                        lower_at_or_above_fix = True
                except ValueError:
                    pass
        if not lower_at_or_above_fix:
            # Never loosen an existing tighter upper bound
            keep_existing_upper = False
            if upper_part:
                m_hi = re.match(r"^(<=|<)\s*([vV]?[0-9][0-9A-Za-z._\-+]*)$", upper_part)
                if m_hi:
                    try:
                        cmp_hi = compare_versions(m_hi.group(2), fixed_in_version, ecosystem)
                        if cmp_hi < 0 or (cmp_hi == 0 and m_hi.group(1) == "<"):
                            keep_existing_upper = True
                    except ValueError:
                        pass
            if not keep_existing_upper:
                upper_part = f"<{fixed_in_version}"
    elif open_ended:
        if upper_part and preserve_upper_bounds and upper_part in preserve_upper_bounds:
            pass
        else:
            upper_part = None

    out_parts: list[str] = []
    if lower_part:
        out_parts.append(lower_part)
    out_parts.extend(other_parts)
    if upper_part:
        out_parts.append(upper_part)
    combined = ", ".join(out_parts) if out_parts else "*"
    if len(combined) > 120:
        raise ValueError(f"Combined version range clause exceeds 120-char schema limit: {combined!r}")
    return combined


def _extract_declared_lower_bound(ranges: list[str] | None, ecosystem: str) -> str | None:
    """Return the lowest explicit lower bound across all clauses, or None if any clause is unbounded below."""
    cleaned = [str(r).strip() for r in (ranges or []) if str(r).strip()]
    if not cleaned:
        return None
    lowers: list[str] = []
    for clause in cleaned:
        if clause == "*":
            return None
        clause_low: str | None = None
        for raw_part in clause.split(","):
            part = raw_part.strip()
            m = re.match(r"^(===|==|>=|>)\s*([vV]?[0-9][0-9A-Za-z._\-+!]*)$", part)
            if not m:
                continue
            cand = m.group(2)
            try:
                if clause_low is None or compare_versions(cand, clause_low, ecosystem) > 0:
                    clause_low = cand
            except ValueError:
                continue
        if clause_low is None:
            return None
        lowers.append(clause_low)
    if not lowers:
        return None
    return min(lowers, key=lambda v: version_sort_key(v, ecosystem))


def _resolve_effective_lower_bound(
    *,
    first_affected_version: str | None,
    lower_bound_status: str | None,
    declared_ranges: list[str] | None,
    ecosystem: str,
) -> str | None:
    """Never let api_incompatible bisect rows push the lower bound above the entry's declared lower bound."""
    if not first_affected_version:
        return None
    if lower_bound_status != "api_incompatible":
        return first_affected_version
    declared_lower = _extract_declared_lower_bound(declared_ranges, ecosystem)
    if declared_lower is None:
        return None
    try:
        if compare_versions(first_affected_version, declared_lower, ecosystem) > 0:
            return None
    except ValueError:
        return None
    return first_affected_version


def _collect_preserved_upper_bounds(
    declared_ranges: list[str] | None,
    fixed_in_devel_version: str | None,
) -> set[str]:
    """Preserve explicit devel behavior-change upper bounds (e.g. `<1.55.6`), never stale `<=latest` caps."""
    preserved: set[str] = set()
    if fixed_in_devel_version and str(fixed_in_devel_version).strip():
        dev_bound = f"<{str(fixed_in_devel_version).strip()}"
        preserved.add(dev_bound)
        return preserved
    return preserved


def tighten_ranges_with_bounds(
    *,
    existing_ranges: list[str] | None,
    first_affected_version: str | None,
    fixed_in_version: str | None,
    open_ended: bool = False,
    ecosystem: str = "pypi",
    lower_bound_status: str | None = None,
    declared_ranges: list[str] | None = None,
    fixed_in_devel_version: str | None = None,
) -> list[str]:
    """Compute schema-valid `effective_affected_ranges` preserving exclusions and tighter bounds.

    When ``open_ended`` is True and ``fixed_in_version`` is None, drops stale upper bounds
    (e.g. ``<=0.7.0``) so future releases remain protected (``["*"]`` or ``[">=lower"]``),
    while preserving explicit upper bounds from ``declared_ranges`` or ``fixed_in_devel_version``
    (e.g. ``<1.55.6`` from behavior_changed devel transitions).
    Never lets an ``api_incompatible`` boundary raise the lower bound above ``declared_ranges``,
    and never leaves a stale lower bound below ``declared_ranges`` (e.g. ``>=0.4.0`` when
    ``declared_ranges`` starts at ``>=0.5.2``).
    """
    effective_first = _resolve_effective_lower_bound(
        first_affected_version=first_affected_version,
        lower_bound_status=lower_bound_status,
        declared_ranges=declared_ranges if declared_ranges is not None else existing_ranges,
        ecosystem=ecosystem,
    )
    declared_lower = _extract_declared_lower_bound(declared_ranges, ecosystem)
    if declared_lower:
        if not effective_first:
            effective_first = declared_lower
        else:
            try:
                if compare_versions(declared_lower, effective_first, ecosystem) > 0:
                    effective_first = declared_lower
            except ValueError:
                pass
    preserved_uppers = _collect_preserved_upper_bounds(declared_ranges, fixed_in_devel_version)
    cleaned = [str(r).strip() for r in (existing_ranges or []) if str(r).strip()]
    if not cleaned:
        cleaned = ["*"]
    out: list[str] = []
    for clause in cleaned:
        tightened = _tighten_single_clause(
            clause,
            ecosystem=ecosystem,
            first_affected_version=effective_first,
            fixed_in_version=fixed_in_version,
            open_ended=open_ended,
            preserve_upper_bounds=preserved_uppers,
        )
        if tightened not in out:
            out.append(tightened)
    return out or ["*"]


_STAGE_A_ERROR_LINE_RE = re.compile(r"^\s*(?:Error(?:\s+in\b|:)|ERROR:|Python pin mismatch:)")


def _extract_stage_a_error_excerpt(err: str, *, max_chars: int = 300) -> str:
    """Extract the root-cause trailing Error block (or trailing `max_chars` tail) from Stage A stderr."""
    cleaned = str(err or "").strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    err_indices = [idx for idx, line in enumerate(lines) if _STAGE_A_ERROR_LINE_RE.match(line)]
    for idx in err_indices:
        candidate = "\n".join(lines[idx:]).strip()
        if candidate and len(candidate) <= max_chars:
            return candidate
    if err_indices:
        excerpt = "\n".join(lines[err_indices[-1] :]).strip()
        if excerpt:
            return excerpt[:max_chars]
    return cleaned[-max_chars:].strip()


def build_tested_version_record(
    *,
    version: str,
    ecosystem: str,
    status: str,
    method: str,
    run_result: dict[str, Any] | None = None,
    checked_at: str | None = None,
    notes: str | None = None,
    channel: str | None = None,
    released_at: str | None = None,
    bioc_release: str | None = None,
) -> dict[str, Any]:
    ver_s = str(version).strip()
    if not ver_s or len(ver_s) > 64:
        raise ValueError(f"Invalid version length for version_matrix.yaml (1..64 required): {version!r}")
    rec: dict[str, Any] = {
        "version": ver_s,
        "ecosystem": str(ecosystem).strip().lower(),
        "status": str(status).strip(),
        "checked_at": str(checked_at or utc_now_iso()).strip(),
        "method": str(method).strip(),
    }
    if channel and str(channel).strip().lower() == "devel":
        rec["channel"] = "devel"
    b_rel = str(bioc_release or "").strip()
    if b_rel and SAFE_BIOC_RELEASE.match(b_rel):
        rec["bioc_release"] = b_rel
    rel_dt = str(released_at or "").strip()[:10]
    if not rel_dt and b_rel in BIOC_RELEASE_DATES and rec.get("channel") != "devel":
        rel_dt = BIOC_RELEASE_DATES[b_rel]
    if rel_dt and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", rel_dt):
        rec["released_at"] = rel_dt
    if isinstance(run_result, dict):
        repro = run_result.get("repro_execution")
        if isinstance(repro, dict):
            if "expected_value" in repro and repro.get("expected_value") is not None:
                rec["expected_value"] = _normalize_scalar_value(repro.get("expected_value"))
            if "actual_value" in repro and repro.get("actual_value") is not None:
                rec["actual_value"] = _normalize_scalar_value(repro.get("actual_value"))
            _attach_repro_extras(rec, repro)
        c_img = str(run_result.get("container_image") or "").strip()
        if c_img:
            rec["container_image"] = c_img[:200]
        if status == "install_unavailable":
            err = str(run_result.get("stage_a_error") or "").strip()
            if err:
                # Prefix every diagnostic line so untrusted installer output cannot inject GHA `::` commands
                safe_lines = "\n".join(f"  | {line}" for line in err.splitlines())
                print(f"[Stage A error] {ver_s} ({rec['ecosystem']}):\n{safe_lines}", file=sys.stderr)
            if not notes:
                excerpt = _extract_stage_a_error_excerpt(err, max_chars=300) if err else ""
                notes = (
                    f"Stage A binary install unavailable: {excerpt}"
                    if excerpt
                    else "Stage A binary install unavailable."
                )
        elif not notes and status == "api_incompatible":
            rc = (repro or {}).get("exit_code") if isinstance(repro, dict) else None
            stderr = str((repro or {}).get("stderr_excerpt") or "").strip()
            first_line = stderr.splitlines()[-1] if stderr else ""
            notes = f"API incompatible (exit={rc}): {first_line[:300]}".strip(": ")
    if notes and str(notes).strip():
        rec["notes"] = str(notes).strip()[:1000]
    return rec


def merge_tested_versions(
    existing: list[dict[str, Any]],
    new_records: list[dict[str, Any]],
    ecosystem: str,
) -> list[dict[str, Any]]:
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in existing:
        if isinstance(rec, dict) and rec.get("version"):
            by_key[(str(rec["version"]).strip(), str(rec.get("ecosystem") or ecosystem).strip().lower())] = dict(rec)
    for rec in new_records:
        if isinstance(rec, dict) and rec.get("version"):
            key = (str(rec["version"]).strip(), str(rec.get("ecosystem") or ecosystem).strip().lower())
            prev = by_key.get(key)
            merged_rec = dict(rec)
            if prev is not None:
                prev_ts = str(prev.get("checked_at") or "").strip()
                new_ts = str(rec.get("checked_at") or "").strip()
                if prev_ts and new_ts and prev_ts > new_ts:
                    continue
                # Preserve curated behavior_changed annotations on not_reproduced rows
                if (
                    prev.get("behavior_changed")
                    and (prev.get("status") == rec.get("status") or rec.get("status") == "not_reproduced")
                    and "behavior_changed" not in merged_rec
                ):
                    merged_rec["behavior_changed"] = True
                    if prev.get("behavior_change_summary") and not merged_rec.get("behavior_change_summary"):
                        merged_rec["behavior_change_summary"] = prev["behavior_change_summary"]
            by_key[key] = merged_rec
    merged = list(by_key.values())
    merged.sort(key=lambda r: version_sort_key(str(r["version"]), str(r.get("ecosystem") or ecosystem)))
    return merged


def merge_version_matrix_docs(
    base_doc: dict[str, Any] | None,
    incoming_doc: dict[str, Any],
    ecosystem: str,
) -> dict[str, Any]:
    """Conflict-free structural merge of two version_matrix.yaml documents (e.g. concurrent release + devel watch jobs)."""
    if not isinstance(base_doc, dict) or not base_doc:
        return sanitize_version_matrix_doc(incoming_doc)

    def _pick_version(key: str, *, choose_max: bool) -> str | None:
        a = str(base_doc.get(key) or "").strip()
        b = str(incoming_doc.get(key) or "").strip()
        if a and b:
            cmp_val = compare_versions(a, b, ecosystem)
            if choose_max:
                return a if cmp_val >= 0 else b
            return a if cmp_val <= 0 else b
        return b or a or None

    merged: dict[str, Any] = {
        "schema_version": "1.0",
        "entry_id": str(incoming_doc.get("entry_id") or base_doc.get("entry_id") or ""),
    }

    base_fixed = str(base_doc.get("fixed_in_version") or "").strip()
    inc_fixed = str(incoming_doc.get("fixed_in_version") or "").strip()
    fixed_ver = _pick_version("fixed_in_version", choose_max=False)
    if fixed_ver:
        merged["fixed_in_version"] = fixed_ver
        if base_fixed and not inc_fixed:
            merged["effective_affected_ranges"] = base_doc.get("effective_affected_ranges") or incoming_doc.get("effective_affected_ranges")
            merged["open_ended_until_fixed"] = False
        elif inc_fixed and not base_fixed:
            merged["effective_affected_ranges"] = incoming_doc.get("effective_affected_ranges") or base_doc.get("effective_affected_ranges")
            merged["open_ended_until_fixed"] = False
        else:
            src_doc = base_doc if fixed_ver == base_fixed else incoming_doc
            merged["effective_affected_ranges"] = src_doc.get("effective_affected_ranges")
            merged["open_ended_until_fixed"] = False
    else:
        merged["effective_affected_ranges"] = incoming_doc.get("effective_affected_ranges") or base_doc.get("effective_affected_ranges")
        merged["open_ended_until_fixed"] = bool(
            incoming_doc.get("open_ended_until_fixed", base_doc.get("open_ended_until_fixed", True))
        )

    first_aff = _pick_version("first_affected_version", choose_max=False)
    if first_aff:
        merged["first_affected_version"] = first_aff
    fixed_dev = _pick_version("fixed_in_devel_version", choose_max=False)
    if fixed_dev:
        merged["fixed_in_devel_version"] = fixed_dev
    latest_rel = _pick_version("latest_upstream_version", choose_max=True)
    if latest_rel:
        merged["latest_upstream_version"] = latest_rel
    latest_dev = _pick_version("latest_devel_version", choose_max=True)
    if latest_dev:
        merged["latest_devel_version"] = latest_dev

    ts_a = str(base_doc.get("last_upstream_check_at") or "").strip()
    ts_b = str(incoming_doc.get("last_upstream_check_at") or "").strip()
    if ts_a or ts_b:
        merged["last_upstream_check_at"] = max(ts_a, ts_b)

    merged["tested_versions"] = merge_tested_versions(
        list(base_doc.get("tested_versions") or []),
        list(incoming_doc.get("tested_versions") or []),
        ecosystem,
    )

    git_origin = incoming_doc.get("git_origin") or base_doc.get("git_origin")
    if isinstance(git_origin, dict) and git_origin.get("earliest_commit_sha"):
        merged["git_origin"] = git_origin

    return sanitize_version_matrix_doc(merged)


def sanitize_version_matrix_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a clean dict conforming strictly to `schema/version-matrix.schema.json` (no extra/null fields)."""
    out: dict[str, Any] = {
        "schema_version": "1.0",
        "entry_id": str(doc["entry_id"]),
    }
    if doc.get("effective_affected_ranges"):
        out["effective_affected_ranges"] = [str(r).strip() for r in doc["effective_affected_ranges"] if str(r).strip()]
    if isinstance(doc.get("open_ended_until_fixed"), bool):
        out["open_ended_until_fixed"] = doc["open_ended_until_fixed"]
    for str_key in (
        "first_affected_version",
        "fixed_in_version",
        "fixed_in_devel_version",
        "latest_upstream_version",
        "latest_devel_version",
    ):
        val = doc.get(str_key)
        if val is not None and str(val).strip():
            s = str(val).strip()
            if len(s) > 64:
                raise ValueError(f"{str_key} exceeds 64-char schema limit: {s!r}")
            out[str_key] = s
    if doc.get("last_upstream_check_at") is not None and str(doc.get("last_upstream_check_at")).strip():
        out["last_upstream_check_at"] = str(doc["last_upstream_check_at"]).strip()
    out["tested_versions"] = list(doc.get("tested_versions") or [])
    if not out["tested_versions"]:
        raise ValueError(f"Refusing to write schema-invalid version_matrix.yaml for {out['entry_id']}: tested_versions is empty")
    git_origin = doc.get("git_origin")
    if isinstance(git_origin, dict) and git_origin.get("earliest_commit_sha"):
        clean_go: dict[str, Any] = {
            "repo_url": str(git_origin["repo_url"]).strip(),
            "source_locations": [str(s).strip() for s in git_origin["source_locations"] if str(s).strip()],
            "earliest_commit_sha": str(git_origin["earliest_commit_sha"]).strip(),
            "earliest_commit_date": str(git_origin["earliest_commit_date"]).strip(),
            "earliest_commit_subject": str(git_origin["earliest_commit_subject"]).strip()[:400],
            "checked_at": str(git_origin["checked_at"]).strip(),
            "evidence_kind": "git_history_hint",
        }
        tag = git_origin.get("first_containing_tag")
        if tag is not None and str(tag).strip():
            clean_go["first_containing_tag"] = str(tag).strip()[:128]
        for ok_k, max_len in (("origin_version", 64), ("origin_release_date", 10), ("origin_bioc_release", 16)):
            ov = git_origin.get(ok_k)
            if ov is not None and str(ov).strip():
                clean_go[ok_k] = str(ov).strip()[:max_len]
        out["git_origin"] = clean_go
    return out


def save_version_matrix(entry_dir: Path, doc: dict[str, Any]) -> Path:
    vm_path = resolve_contained_path(entry_dir, "version_matrix.yaml", must_exist=False, field_name="version_matrix.yaml")
    clean = sanitize_version_matrix_doc(doc)
    vm_path.write_text(yaml.safe_dump(clean, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return vm_path


# ---------------------------------------------------------------------------
# Sandbox subprocess invocation (`runner/execute_mre.py --override-target-version`)
# ---------------------------------------------------------------------------


def invoke_sandbox_for_version(
    entry_dir: Path,
    version: str,
    *,
    bioc_release: str | None = None,
    cran_snapshot: str | None = None,
    timeout: int = 720,
) -> dict[str, Any]:
    """Invoke `runner/execute_mre.py --override-target-version <version> --json` and return parsed report."""
    cmd = [
        sys.executable,
        str(ROOT / "runner" / "execute_mre.py"),
        str(entry_dir),
        "--override-target-version",
        str(version),
        "--json",
    ]
    if bioc_release:
        cmd.extend(["--override-bioc-release", str(bioc_release)])
    if cran_snapshot:
        cmd.extend(["--override-cran-snapshot", str(cran_snapshot)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if not proc.stdout.strip():
        raise RuntimeError(
            f"runner/execute_mre.py produced no JSON output (exit={proc.returncode}): {proc.stderr[-1000:]}"
        )
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Submode 1: --check-latest
# ---------------------------------------------------------------------------


def _range_clause_matches_version(version: str, clause: str, ecosystem: str) -> bool:
    """Return True if a version matches a single comma-separated comparator clause (stdlib-safe)."""
    cleaned = str(clause or "").strip()
    if not cleaned:
        return False
    if cleaned == "*":
        return True
    for part in [p.strip() for p in cleaned.split(",") if p.strip()]:
        m = re.match(r"^(===|==|!=|<=|>=|<|>)\s*([vV]?[0-9][0-9A-Za-z._\-+]*)$", part)
        if not m:
            return True  # fail-closed: unknown comparator cannot prove exclusion
        op, bound = m.group(1), m.group(2)
        try:
            cmp_val = compare_versions(version, bound, ecosystem)
        except ValueError:
            return True
        if op in ("==", "===") and cmp_val != 0:
            return False
        if op == "!=" and cmp_val == 0:
            return False
        if op == "<" and not (cmp_val < 0):
            return False
        if op == "<=" and not (cmp_val <= 0):
            return False
        if op == ">" and not (cmp_val > 0):
            return False
        if op == ">=" and not (cmp_val >= 0):
            return False
    return True


def is_version_matrix_verified_fixed(
    version_matrix: dict[str, Any] | None,
    ecosystem: str,
    *,
    observed_reproduced_version: str | None = None,
) -> bool:
    """Return True only when version_matrix proves a release fix over an earlier reproduced baseline with zero regressions."""
    if not isinstance(version_matrix, dict):
        return False
    if version_matrix.get("open_ended_until_fixed") is not False:
        return False
    fixed_ver = str(version_matrix.get("fixed_in_version") or "").strip()
    if not fixed_ver:
        return False
    tested = version_matrix.get("tested_versions") or []
    if not isinstance(tested, list) or not tested:
        return False

    eff_ranges = [str(r).strip() for r in (version_matrix.get("effective_affected_ranges") or []) if str(r).strip()]
    if eff_ranges and any(_range_clause_matches_version(fixed_ver, r, ecosystem) for r in eff_ranges):
        return False

    has_earlier_repro = False
    if observed_reproduced_version:
        obs_clean = str(observed_reproduced_version).strip()
        if obs_clean:
            try:
                if compare_versions(obs_clean, fixed_ver, ecosystem) >= 0:
                    return False
            except ValueError:
                return False
            has_earlier_repro = True

    has_verified_not_repro = False
    for tv in tested:
        if not isinstance(tv, dict):
            continue
        if str(tv.get("channel") or "release").strip().lower() == "devel":
            continue
        tv_ver = str(tv.get("version") or "").strip()
        tv_status = str(tv.get("status") or "").strip()
        tv_method = str(tv.get("method") or "").strip()
        if not tv_ver:
            continue
        try:
            cmp_val = compare_versions(tv_ver, fixed_ver, ecosystem)
        except ValueError:
            if tv_status == "reproduced":
                return False
            continue
        if tv_status == "reproduced":
            if cmp_val >= 0:
                return False
            has_earlier_repro = True
        if tv_status == "not_reproduced" and cmp_val == 0:
            if bool(tv.get("behavior_changed")):
                return False
            if tv_method in ("upstream_watch", "backtest_bisect", "sandbox_docker"):
                has_verified_not_repro = True
    return has_verified_not_repro and has_earlier_repro


def _load_signed_observed_reproduced_version(entry_dir: Path) -> str | None:
    try:
        vp = resolve_contained_path(entry_dir, "verification.json", must_exist=False, field_name="verification.json")
        if not vp.is_file():
            return None
        vdoc = json.loads(vp.read_text(encoding="utf-8"))
        # Verify Ed25519 signature whenever active trusted signers exist (fail closed on tampered receipts)
        signers_path = ROOT / "keys" / "trusted_signers.json"
        if signers_path.is_file():
            try:
                from scripts.sign_receipt import load_trusted_signers, verify_verification_report
                signers = load_trusted_signers(signers_path)
                has_active = any(isinstance(s, dict) and s.get("status") == "active" for s in signers.values())
                sig_status = str(((vdoc.get("integrity") or {}).get("signature_status")) or "")
                if has_active and sig_status == "signed_ed25519":
                    ok_sig, _ = verify_verification_report(vdoc, trusted_signers=signers)
                    if not ok_sig:
                        return None
            except Exception:
                return None
        rx = vdoc.get("repro_execution")
        if isinstance(rx, dict) and rx.get("reproduced") is True:
            obs = str(vdoc.get("observed_target_version") or "").strip()
            return obs or None
    except Exception:
        return None
    return None


def is_version_matrix_closed_by_behavior_change(
    version_matrix: dict[str, Any] | None,
    ecosystem: str,
) -> bool:
    """Return True only when a curator has explicitly bounded an advisory after a stable release removed/replaced the behaviour.

    Devel-only behavior_changed rows NEVER close tracking; automated watchers never flip open_ended_until_fixed=False
    on behavior_changed rows without explicit curator adjudication.
    """
    if not isinstance(version_matrix, dict):
        return False
    if version_matrix.get("open_ended_until_fixed") is not False:
        return False
    tested = version_matrix.get("tested_versions") or []
    if not isinstance(tested, list) or not tested:
        return False
    eff_ranges = [str(r).strip() for r in (version_matrix.get("effective_affected_ranges") or []) if str(r).strip()]
    if not eff_ranges or "*" in eff_ranges:
        return False
    repro_rels = sorted(
        [
            str(tv["version"]).strip()
            for tv in tested
            if isinstance(tv, dict)
            and str(tv.get("channel") or "release").strip().lower() != "devel"
            and tv.get("status") == "reproduced"
            and tv.get("version")
        ],
        key=lambda v: version_sort_key(v, ecosystem),
    )
    if not repro_rels:
        return False
    highest_repro = repro_rels[-1]
    beh_rels = [
        str(tv["version"]).strip()
        for tv in tested
        if isinstance(tv, dict)
        and str(tv.get("channel") or "release").strip().lower() != "devel"
        and tv.get("status") == "not_reproduced"
        and bool(tv.get("behavior_changed"))
        and tv.get("version")
        and compare_versions(str(tv["version"]).strip(), highest_repro, ecosystem) > 0
    ]
    if not beh_rels:
        return False
    # Every stable behavior_changed release after highest_repro must be excluded by effective_affected_ranges
    return all(
        not any(_range_clause_matches_version(bv, r, ecosystem) for r in eff_ranges)
        for bv in beh_rels
    )


def is_advisory_open_for_watch(
    entry: dict[str, Any],
    version_matrix: dict[str, Any] | None = None,
    *,
    observed_reproduced_version: str | None = None,
) -> bool:
    target = entry.get("target") or {}
    eco = str(target.get("ecosystem") or "").strip().lower()
    if version_matrix is not None and (
        is_version_matrix_verified_fixed(
            version_matrix,
            eco,
            observed_reproduced_version=observed_reproduced_version,
        )
        or is_version_matrix_closed_by_behavior_change(version_matrix, eco)
    ):
        return False
    status = str((entry.get("maintainer_status") or {}).get("status") or "").strip()
    default_affected = bool(target.get("default_affected_in_latest", False))
    return (status != "patched_in_release") or default_affected


def check_latest_versions(
    entries_root: Path,
    *,
    registry: RegistryClient | None = None,
    entry_id_filter: str | None = None,
    run_sandbox: bool = False,
    sandbox_runner: Callable[..., dict[str, Any]] | None = None,
    channel: str = "release",
) -> dict[str, Any]:
    chan = str(channel or "release").strip().lower()
    if chan not in ("release", "devel", "both"):
        raise ValueError(f"Invalid watch channel (expected release, devel, or both): {channel!r}")
    client = registry or RegistryClient()
    runner_fn = sandbox_runner or invoke_sandbox_for_version
    checked_at = utc_now_iso()

    entry_dirs = discover_entry_dirs(entries_root)
    results: list[dict[str, Any]] = []
    updates_needed: list[dict[str, Any]] = []

    for edir in entry_dirs:
        entry_yaml_path = resolve_contained_path(edir, "entry.yaml", must_exist=True, field_name="entry.yaml")
        entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
        eid = str(entry.get("id") or "").strip()
        if entry_id_filter and eid != entry_id_filter:
            continue
        vm_existing: dict[str, Any] | None = None
        obs_repro_ver: str | None = None
        if not entry_id_filter:
            vm_path_existing = resolve_contained_path(
                edir, "version_matrix.yaml", must_exist=False, field_name="version_matrix.yaml"
            )
            if vm_path_existing.is_file():
                try:
                    loaded_vm = yaml.safe_load(vm_path_existing.read_text(encoding="utf-8"))
                    if isinstance(loaded_vm, dict):
                        vm_existing = loaded_vm
                except Exception:
                    vm_existing = None
            obs_repro_ver = _load_signed_observed_reproduced_version(edir)
        if not is_advisory_open_for_watch(
            entry,
            version_matrix=vm_existing,
            observed_reproduced_version=obs_repro_ver,
        ):
            continue

        target = entry.get("target") or {}
        pkg = str(target.get("package") or "").strip()
        eco = str(target.get("ecosystem") or "").strip().lower()
        m_status = str((entry.get("maintainer_status") or {}).get("status") or "").strip()
        default_aff = bool(target.get("default_affected_in_latest", False))

        rel_entry_dir = (
            edir.resolve().relative_to(ROOT.resolve()).as_posix()
            if edir.resolve().is_relative_to(ROOT.resolve())
            else str(edir)
        )

        if eco not in ("pypi", "cran", "bioconductor"):
            results.append(
                {
                    "entry_id": eid,
                    "entry_dir": rel_entry_dir,
                    "package": pkg,
                    "ecosystem": eco,
                    "status": m_status,
                    "default_affected_in_latest": default_aff,
                    "needs_verification": False,
                    "skipped_reason": f"unsupported_ecosystem:{eco}",
                }
            )
            continue

        vm_doc = load_or_init_version_matrix(edir, entry)
        raw_tested = [r for r in (vm_doc.get("tested_versions") or []) if isinstance(r, dict) and r.get("version")]
        tested_list = [str(r["version"]).strip() for r in raw_tested]
        release_tested_list = [
            str(r["version"]).strip()
            for r in raw_tested
            if str(r.get("channel") or "release").strip().lower() != "devel"
        ]
        devel_tested_list = [
            str(r["version"]).strip()
            for r in raw_tested
            if str(r.get("channel") or "release").strip().lower() == "devel"
        ]
        env_pin = _extract_env_target_version(edir, entry)
        tested_set = set(tested_list)

        latest_ver: str | None = None
        bioc_release: str | None = None
        devel_version: str | None = None
        devel_bioc_release: str | None = None
        cran_snapshot: str | None = None
        lookup_error: str | None = None

        try:
            if eco == "pypi":
                latest_ver = client.get_pypi_latest_stable(pkg)
            elif eco == "cran":
                cran_meta = client.get_cran_latest(pkg)
                latest_ver = str(cran_meta.get("Version") or "").strip() or None
                pub_raw = str(cran_meta.get("Date/Publication") or "").strip()
                if len(pub_raw) >= 10 and SAFE_CRAN_SNAPSHOT.match(pub_raw[:10]):
                    cran_snapshot = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            elif eco == "bioconductor":
                bioc_meta = client.get_bioc_latest(pkg)
                latest_ver = str(bioc_meta.get("version") or "").strip() or None
                bioc_release = bioc_meta.get("bioc_release")
                devel_version = str(bioc_meta.get("devel_version") or "").strip() or None
                devel_bioc_release = bioc_meta.get("devel_bioc_release")
                if bioc_release:
                    cran_snapshot = "latest"
        except Exception as exc:
            lookup_error = str(exc)

        max_tested: str | None = None
        if release_tested_list:
            max_tested = sorted(release_tested_list, key=lambda v: version_sort_key(v, eco))[-1]
        max_tested_devel: str | None = None
        if devel_tested_list:
            max_tested_devel = sorted(devel_tested_list, key=lambda v: version_sort_key(v, eco))[-1]

        has_newer_untested = False
        if chan in ("release", "both") and latest_ver and not lookup_error:
            if latest_ver not in tested_set:
                if max_tested is None:
                    has_newer_untested = True
                else:
                    try:
                        has_newer_untested = compare_versions(latest_ver, max_tested, eco) > 0
                    except ValueError:
                        has_newer_untested = True

        has_newer_devel = False
        if chan in ("devel", "both") and eco == "bioconductor" and devel_version and not lookup_error:
            devel_already_fixed = bool(str(vm_doc.get("fixed_in_devel_version") or "").strip())
            if devel_version not in tested_set and (entry_id_filter is not None or not devel_already_fixed):
                if max_tested_devel is None:
                    has_newer_devel = True
                else:
                    try:
                        has_newer_devel = compare_versions(devel_version, max_tested_devel, eco) > 0
                    except ValueError:
                        has_newer_devel = True

        item: dict[str, Any] = {
            "entry_id": eid,
            "entry_dir": rel_entry_dir,
            "package": pkg,
            "ecosystem": eco,
            "channel": "release",
            "status": m_status,
            "default_affected_in_latest": default_aff,
            "pinned_env_version": env_pin,
            "tested_versions": sorted(tested_set, key=lambda v: version_sort_key(v, eco)),
            "max_tested_version": max_tested,
            "latest_upstream_version": latest_ver,
            "bioc_release": bioc_release,
            "devel_version": devel_version,
            "devel_bioc_release": devel_bioc_release,
            "needs_verification": has_newer_untested,
            "devel_needs_verification": has_newer_devel,
            "lookup_error": lookup_error,
            "sandbox_outcome": None,
        }

        if has_newer_untested and latest_ver is not None:
            if run_sandbox:
                run_res = runner_fn(
                    edir,
                    latest_ver,
                    bioc_release=bioc_release,
                    cran_snapshot=cran_snapshot,
                )
                ver_status = classify_version_run(run_res, entry)
                now_ts = utc_now_iso()
                new_rec = build_tested_version_record(
                    version=latest_ver,
                    ecosystem=eco,
                    status=ver_status,
                    method="upstream_watch",
                    run_result=run_res,
                    checked_at=now_ts,
                    bioc_release=bioc_release,
                )
                rel_drifted = _detect_expected_value_drift(new_rec, vm_doc.get("tested_versions") or [])
                vm_doc["tested_versions"] = merge_tested_versions(
                    vm_doc.get("tested_versions") or [],
                    [new_rec],
                    eco,
                )
                vm_doc["latest_upstream_version"] = latest_ver
                vm_doc["last_upstream_check_at"] = now_ts

                repro_vers = [
                    str(r["version"])
                    for r in vm_doc["tested_versions"]
                    if r.get("status") == "reproduced"
                    and str(r.get("channel") or "release").strip().lower() != "devel"
                ]
                highest_repro = (
                    sorted(repro_vers, key=lambda v: version_sort_key(v, eco))[-1]
                    if repro_vers
                    else None
                )

                if ver_status == "not_reproduced":
                    # Never auto-mark a release as fixed or tighten ranges when expected_value drifted
                    # or the run was flagged behavior_changed (hold open for maintainer review).
                    if (
                        not rel_drifted
                        and not bool(new_rec.get("behavior_changed"))
                        and highest_repro is not None
                        and compare_versions(latest_ver, highest_repro, eco) > 0
                    ):
                        existing_fixed = vm_doc.get("fixed_in_version")
                        if not existing_fixed or compare_versions(latest_ver, str(existing_fixed), eco) < 0:
                            vm_doc["fixed_in_version"] = latest_ver
                        vm_doc["open_ended_until_fixed"] = False
                        vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
                            existing_ranges=vm_doc.get("effective_affected_ranges")
                            or target.get("affected_version_ranges"),
                            first_affected_version=None,
                            fixed_in_version=vm_doc["fixed_in_version"],
                            open_ended=False,
                            ecosystem=eco,
                            declared_ranges=target.get("affected_version_ranges"),
                            fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
                        )
                elif ver_status == "reproduced":
                    existing_fixed = vm_doc.get("fixed_in_version")
                    if existing_fixed and compare_versions(latest_ver, str(existing_fixed), eco) >= 0:
                        # Newer release reproduced after an earlier fix -> regression reopens advisory!
                        vm_doc.pop("fixed_in_version", None)
                    if not vm_doc.get("fixed_in_version"):
                        vm_doc["open_ended_until_fixed"] = True
                        vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
                            existing_ranges=vm_doc.get("effective_affected_ranges")
                            or target.get("affected_version_ranges"),
                            first_affected_version=None,
                            fixed_in_version=None,
                            open_ended=True,
                            ecosystem=eco,
                            declared_ranges=target.get("affected_version_ranges"),
                            fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
                        )
                # For api_incompatible and install_unavailable: record status ONLY; never mark fixed or tighten ranges!

                save_version_matrix(edir, vm_doc)
                item["sandbox_outcome"] = {
                    "status": ver_status,
                    "tested_version": latest_ver,
                    "fixed_in_version": vm_doc.get("fixed_in_version"),
                    "effective_affected_ranges": vm_doc.get("effective_affected_ranges"),
                    "expected_value": new_rec.get("expected_value"),
                    "actual_value": new_rec.get("actual_value"),
                    "behavior_changed": bool(new_rec.get("behavior_changed")),
                    "behavior_change_summary": new_rec.get("behavior_change_summary"),
                    "expected_value_drifted": bool(rel_drifted),
                    "notes": new_rec.get("notes"),
                }
            updates_needed.append(item)

        if has_newer_devel and devel_version is not None:
            devel_item: dict[str, Any] = {
                **item,
                "channel": "devel",
                "latest_upstream_version": devel_version,
                "bioc_release": devel_bioc_release,
                "needs_verification": True,
                "sandbox_outcome": None,
            }
            if run_sandbox:
                run_res = runner_fn(
                    edir,
                    devel_version,
                    bioc_release=devel_bioc_release,
                    cran_snapshot="latest",
                )
                ver_status = classify_version_run(run_res, entry)
                now_ts = utc_now_iso()
                new_rec = build_tested_version_record(
                    version=devel_version,
                    ecosystem=eco,
                    status=ver_status,
                    method="upstream_watch",
                    run_result=run_res,
                    checked_at=now_ts,
                    channel="devel",
                    bioc_release=devel_bioc_release,
                )
                devel_drifted = _detect_expected_value_drift(new_rec, vm_doc.get("tested_versions") or [])
                vm_doc["tested_versions"] = merge_tested_versions(
                    vm_doc.get("tested_versions") or [],
                    [new_rec],
                    eco,
                )
                vm_doc["latest_devel_version"] = devel_version
                vm_doc["last_upstream_check_at"] = now_ts

                all_repro_vers = [
                    str(r["version"])
                    for r in vm_doc["tested_versions"]
                    if r.get("status") == "reproduced"
                ]
                highest_repro = (
                    sorted(all_repro_vers, key=lambda v: version_sort_key(v, eco))[-1]
                    if all_repro_vers
                    else None
                )
                if ver_status == "not_reproduced":
                    if highest_repro is not None and compare_versions(devel_version, highest_repro, eco) > 0:
                        existing_fixed_dev = vm_doc.get("fixed_in_devel_version")
                        if not existing_fixed_dev or compare_versions(devel_version, str(existing_fixed_dev), eco) < 0:
                            vm_doc["fixed_in_devel_version"] = devel_version
                elif ver_status == "reproduced":
                    existing_fixed_dev = vm_doc.get("fixed_in_devel_version")
                    if existing_fixed_dev and compare_versions(devel_version, str(existing_fixed_dev), eco) >= 0:
                        vm_doc.pop("fixed_in_devel_version", None)
                # IMPORTANT: devel tests NEVER close open release ranges or set release fixed_in_version.

                save_version_matrix(edir, vm_doc)
                devel_item["sandbox_outcome"] = {
                    "status": ver_status,
                    "channel": "devel",
                    "tested_version": devel_version,
                    "fixed_in_version": vm_doc.get("fixed_in_version"),
                    "fixed_in_devel_version": vm_doc.get("fixed_in_devel_version"),
                    "effective_affected_ranges": vm_doc.get("effective_affected_ranges"),
                    "expected_value": new_rec.get("expected_value"),
                    "actual_value": new_rec.get("actual_value"),
                    "behavior_changed": bool(new_rec.get("behavior_changed")),
                    "behavior_change_summary": new_rec.get("behavior_change_summary"),
                    "expected_value_drifted": bool(devel_drifted),
                    "notes": new_rec.get("notes"),
                }
            updates_needed.append(devel_item)

        results.append(item)

    return {
        "checked_at": checked_at,
        "entries_checked": len(results),
        "http_requests": client.http_request_count,
        "updates_needed_count": len(updates_needed),
        "updates_needed": updates_needed,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Submode 2: --backtest (O(log2 N) deterministic binary-search version bisector)
# ---------------------------------------------------------------------------


def _pick_nearest_untested(left_excl: int, right_excl: int, statuses: dict[int, str]) -> int | None:
    """Pick the midpoint inside (left_excl, right_excl), stepping outward past skipped/tested indices."""
    if right_excl - left_excl <= 1:
        return None
    mid = (left_excl + right_excl) // 2
    max_offset = max(mid - left_excl, right_excl - mid)
    for offset in range(max_offset + 1):
        candidates = [mid] if offset == 0 else [mid - offset, mid + offset]
        for idx in candidates:
            if left_excl < idx < right_excl and idx not in statuses:
                return idx
    return None


def bisect_version_history(
    candidates: list[dict[str, Any]],
    *,
    ecosystem: str,
    probe_fn: Callable[[dict[str, Any]], tuple[str, dict[str, Any] | None]],
    known_statuses: dict[str, str] | None = None,
    anchor_version: str | None = None,
    max_steps: int = 8,
) -> dict[str, Any]:
    """Deterministic O(log2 N) bisection over ascending `candidates` to locate affected & fixed bounds.

    Rules:
      - ``install_unavailable`` is skipped cleanly (probing nearest neighbor inside current bracket).
      - ``api_incompatible`` acts as a lower boundary (function/API did not exist yet) and NEVER
        acts as an upper fixed boundary (API breaks on newer versions never mark an advisory safe).
      - ``not_reproduced`` acts as a lower boundary below known reproduced versions, and as an upper
        ``fixed_in_version`` boundary above known reproduced versions.
      - Runs at most ``max_steps`` calls to ``probe_fn``.
    """
    if not candidates:
        return {
            "steps_used": 0,
            "max_steps": max_steps,
            "tested_order": [],
            "statuses": {},
            "first_affected_version": None,
            "fixed_in_version": None,
            "still_affected_in_latest": None,
        }

    versions = [str(c["version"]) for c in candidates]
    n = len(versions)
    ver_to_idx = {v: i for i, v in enumerate(versions)}

    statuses: dict[int, str] = {}
    tested_records: list[dict[str, Any]] = []
    if known_statuses:
        for v, st in known_statuses.items():
            if v in ver_to_idx:
                statuses[ver_to_idx[v]] = st

    steps_used = 0

    def _run_probe(idx: int) -> str:
        nonlocal steps_used
        if idx in statuses:
            return statuses[idx]
        cand = candidates[idx]
        st, run_res = probe_fn(cand)
        steps_used += 1
        statuses[idx] = st
        tested_records.append(
            {
                "step": steps_used,
                "index": idx,
                "version": cand["version"],
                "status": st,
                "run_result": run_res,
                "candidate": cand,
            }
        )
        return st

    # Identify known reproduced indices (or probe anchor / latest if none known yet)
    repro_indices = sorted(i for i, st in statuses.items() if st == "reproduced")
    if not repro_indices:
        start_idx = n - 1
        if anchor_version:
            if anchor_version in ver_to_idx:
                start_idx = ver_to_idx[anchor_version]
            else:
                # Find nearest version <= anchor_version
                le_idxs = [i for i, v in enumerate(versions) if compare_versions(v, anchor_version, ecosystem) <= 0]
                if le_idxs:
                    start_idx = le_idxs[-1]
        if steps_used < max_steps:
            st = _run_probe(start_idx)
            if st == "reproduced":
                repro_indices = [start_idx]
            elif st == "install_unavailable":
                # Try nearest available neighbor around start_idx
                for offset in range(1, n):
                    if steps_used >= max_steps:
                        break
                    for cand_i in (start_idx - offset, start_idx + offset):
                        if 0 <= cand_i < n and cand_i not in statuses and steps_used < max_steps:
                            st2 = _run_probe(cand_i)
                            if st2 == "reproduced":
                                repro_indices = [cand_i]
                                break
                    if repro_indices:
                        break

    if not repro_indices:
        return {
            "steps_used": steps_used,
            "max_steps": max_steps,
            "tested_order": tested_records,
            "statuses": {versions[i]: st for i, st in sorted(statuses.items())},
            "first_affected_version": None,
            "fixed_in_version": None,
            "still_affected_in_latest": False if statuses.get(n - 1) == "not_reproduced" else None,
        }

    lo_repro = repro_indices[0]
    hi_repro = repro_indices[-1]

    # Phase 1: Upper-bound search (check latest first, then bisect fixed_in_version if fixed!)
    upper_fixed: int | None = None
    existing_upper_fixed = [i for i, st in statuses.items() if i > hi_repro and st == "not_reproduced"]
    if existing_upper_fixed:
        upper_fixed = min(existing_upper_fixed)
    elif hi_repro < n - 1 and steps_used < max_steps:
        # Probe latest available version descending from n - 1 down to hi_repro + 1
        latest_probe = n - 1
        while latest_probe > hi_repro and steps_used < max_steps:
            st = _run_probe(latest_probe)
            if st == "install_unavailable":
                latest_probe -= 1
                continue
            if st == "reproduced":
                hi_repro = latest_probe
            elif st == "not_reproduced":
                upper_fixed = latest_probe
            # If api_incompatible on latest: do NOT mark fixed; stop upper search!
            break

    while upper_fixed is not None and upper_fixed - hi_repro > 1 and steps_used < max_steps:
        probe_idx = _pick_nearest_untested(hi_repro, upper_fixed, statuses)
        if probe_idx is None:
            break
        st = _run_probe(probe_idx)
        if st == "reproduced":
            hi_repro = probe_idx
        elif st == "not_reproduced":
            upper_fixed = probe_idx
        # install_unavailable and api_incompatible inside upper bracket are skipped (never falsely set fixed_in_version!)

    # Phase 2: Lower-bound O(log2 N) search for first_affected_version
    existing_lower_clean = [
        i for i, st in statuses.items() if i < lo_repro and st in ("not_reproduced", "api_incompatible")
    ]
    lower_clean = max(existing_lower_clean) if existing_lower_clean else -1

    while lo_repro - lower_clean > 1 and steps_used < max_steps:
        probe_idx = _pick_nearest_untested(lower_clean, lo_repro, statuses)
        if probe_idx is None:
            break
        st = _run_probe(probe_idx)
        if st == "reproduced":
            lo_repro = probe_idx
        elif st in ("not_reproduced", "api_incompatible"):
            # Function didn't exist yet or wasn't affected yet -> lower boundary moves up
            lower_clean = probe_idx
        # install_unavailable is skipped cleanly by _pick_nearest_untested on next iteration

    # Derive still_affected_in_latest strictly from the latest release's own conclusive status
    latest_st = statuses.get(n - 1)
    still_affected_latest: bool | None = (
        True if latest_st == "reproduced" else (False if latest_st == "not_reproduced" else None)
    )

    # Lower bound is strictly proven ONLY when a conclusive clean/api_incompatible boundary
    # sits directly adjacent to lo_repro (zero install_unavailable gaps in between).
    # Record lower_bound_status so callers distinguish not_reproduced from api_incompatible
    # and never let api_incompatible drop older vulnerable versions from effective_affected_ranges.
    lower_bound_proven = lower_clean == lo_repro - 1 and lower_clean >= 0
    lower_bound_status = statuses.get(lower_clean) if lower_bound_proven else None

    return {
        "steps_used": steps_used,
        "max_steps": max_steps,
        "tested_order": tested_records,
        "statuses": {versions[i]: st for i, st in sorted(statuses.items())},
        "first_affected_version": versions[lo_repro],
        "lower_bound_proven": lower_bound_proven,
        "lower_bound_status": lower_bound_status,
        "fixed_in_version": versions[upper_fixed] if upper_fixed is not None else None,
        "still_affected_in_latest": still_affected_latest,
    }


def backtest_entry(
    entry_dir: Path,
    *,
    max_steps: int = 8,
    dry_run: bool = False,
    registry: RegistryClient | None = None,
    sandbox_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    client = registry or RegistryClient()
    runner_fn = sandbox_runner or invoke_sandbox_for_version

    entry_yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    eid = str(entry["id"])
    target = entry.get("target") or {}
    pkg = str(target.get("package") or "").strip()
    eco = str(target.get("ecosystem") or "").strip().lower()
    runtime_ver = str((entry.get("reproduction") or {}).get("runtime_version") or "3.12").strip()

    if eco == "pypi":
        candidates = client.get_pypi_compatible_releases(pkg, runtime_python=runtime_ver)
    elif eco == "cran":
        candidates = client.get_cran_history(pkg)
    elif eco == "bioconductor":
        candidates = client.get_bioc_history(pkg, min_release="3.17")
    else:
        raise ValueError(f"Backtesting is not supported for ecosystem {eco!r}")

    vm_doc = load_or_init_version_matrix(entry_dir, entry)
    known_statuses = {
        str(r["version"]): str(r["status"])
        for r in (vm_doc.get("tested_versions") or [])
        if isinstance(r, dict) and r.get("version") and r.get("status")
    }
    anchor_ver = _extract_env_target_version(entry_dir, entry)
    if not anchor_ver and known_statuses:
        repro_known = [v for v, st in known_statuses.items() if st == "reproduced"]
        if repro_known:
            anchor_ver = sorted(repro_known, key=lambda v: version_sort_key(v, eco))[-1]

    if dry_run:
        # Compute deterministic bisection plan without running Docker
        plan_probes: list[str] = []

        def _dry_probe(cand: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
            plan_probes.append(str(cand["version"]))
            return "reproduced", None

        sim = bisect_version_history(
            candidates,
            ecosystem=eco,
            probe_fn=_dry_probe,
            known_statuses=known_statuses,
            anchor_version=anchor_ver,
            max_steps=max_steps,
        )
        return {
            "mode": "backtest_dry_run",
            "entry_id": eid,
            "package": pkg,
            "ecosystem": eco,
            "candidate_count": len(candidates),
            "candidate_versions": [c["version"] for c in candidates],
            "anchor_version": anchor_ver,
            "known_statuses": known_statuses,
            "max_steps": max_steps,
            "theoretical_log2_steps": math.ceil(math.log2(max(len(candidates), 1))) if candidates else 0,
            "planned_probe_sequence_if_reproduced": plan_probes,
            "simulated_first_affected_version": sim["first_affected_version"],
        }

    def _live_probe(cand: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        ver = str(cand["version"])
        run_res = runner_fn(
            entry_dir,
            ver,
            bioc_release=cand.get("bioc_release"),
            cran_snapshot=cand.get("cran_snapshot"),
        )
        return classify_version_run(run_res, entry), run_res

    bisect_res = bisect_version_history(
        candidates,
        ecosystem=eco,
        probe_fn=_live_probe,
        known_statuses=known_statuses,
        anchor_version=anchor_ver,
        max_steps=max_steps,
    )

    now_ts = utc_now_iso()
    cand_meta_by_ver = {str(c["version"]): c for c in candidates if isinstance(c, dict) and c.get("version")}
    new_records: list[dict[str, Any]] = []
    for rec in bisect_res["tested_order"]:
        cm = cand_meta_by_ver.get(str(rec["version"])) or {}
        new_records.append(
            build_tested_version_record(
                version=rec["version"],
                ecosystem=eco,
                status=rec["status"],
                method="backtest_bisect",
                run_result=rec.get("run_result"),
                checked_at=now_ts,
                released_at=cm.get("released_at"),
                bioc_release=cm.get("bioc_release"),
            )
        )

    vm_doc["tested_versions"] = merge_tested_versions(vm_doc.get("tested_versions") or [], new_records, eco)
    if candidates:
        cand_latest = str(candidates[-1]["version"])
        prev_latest = vm_doc.get("latest_upstream_version")
        if not prev_latest or compare_versions(cand_latest, str(prev_latest), eco) >= 0:
            vm_doc["latest_upstream_version"] = cand_latest
        vm_doc["last_upstream_check_at"] = now_ts

    # Reconcile first_affected_version across all retained reproduced records
    all_repro_vers = sorted(
        [str(r["version"]) for r in vm_doc["tested_versions"] if r.get("status") == "reproduced"],
        key=lambda v: version_sort_key(v, eco),
    )
    if all_repro_vers:
        vm_doc["first_affected_version"] = all_repro_vers[0]
    elif bisect_res["first_affected_version"]:
        vm_doc["first_affected_version"] = bisect_res["first_affected_version"]

    declared_ranges = target.get("affected_version_ranges")
    lower_bound_status = bisect_res.get("lower_bound_status")
    raw_proven_lower = (
        vm_doc["first_affected_version"]
        if bisect_res.get("lower_bound_proven")
        and bisect_res["first_affected_version"] == vm_doc.get("first_affected_version")
        else None
    )
    proven_lower = _resolve_effective_lower_bound(
        first_affected_version=raw_proven_lower,
        lower_bound_status=lower_bound_status,
        declared_ranges=declared_ranges,
        ecosystem=eco,
    )
    base_ranges = (
        declared_ranges
        if lower_bound_status == "api_incompatible" and proven_lower is None and declared_ranges
        else (vm_doc.get("effective_affected_ranges") or declared_ranges)
    )
    highest_repro = all_repro_vers[-1] if all_repro_vers else None
    existing_fixed = vm_doc.get("fixed_in_version")
    if existing_fixed and highest_repro and compare_versions(highest_repro, str(existing_fixed), eco) >= 0:
        vm_doc.pop("fixed_in_version", None)

    if bisect_res["fixed_in_version"] and highest_repro and compare_versions(bisect_res["fixed_in_version"], highest_repro, eco) > 0:
        vm_doc["fixed_in_version"] = bisect_res["fixed_in_version"]
        vm_doc["open_ended_until_fixed"] = False
        vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
            existing_ranges=base_ranges,
            first_affected_version=proven_lower,
            fixed_in_version=vm_doc["fixed_in_version"],
            open_ended=False,
            ecosystem=eco,
            lower_bound_status=lower_bound_status,
            declared_ranges=declared_ranges,
            fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
        )
    elif bisect_res["still_affected_in_latest"] is True:
        vm_doc.pop("fixed_in_version", None)
        vm_doc["open_ended_until_fixed"] = True
        vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
            existing_ranges=base_ranges,
            first_affected_version=proven_lower,
            fixed_in_version=None,
            open_ended=True,
            ecosystem=eco,
            lower_bound_status=lower_bound_status,
            declared_ranges=declared_ranges,
            fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
        )
    elif proven_lower or (lower_bound_status == "api_incompatible" and declared_ranges):
        vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
            existing_ranges=base_ranges,
            first_affected_version=proven_lower,
            fixed_in_version=vm_doc.get("fixed_in_version"),
            open_ended=bool(vm_doc.get("open_ended_until_fixed")),
            ecosystem=eco,
            lower_bound_status=lower_bound_status,
            declared_ranges=declared_ranges,
            fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
        )

    save_version_matrix(entry_dir, vm_doc)

    return {
        "mode": "backtest",
        "entry_id": eid,
        "package": pkg,
        "ecosystem": eco,
        "candidate_count": len(candidates),
        "steps_used": bisect_res["steps_used"],
        "max_steps": max_steps,
        "first_affected_version": vm_doc.get("first_affected_version"),
        "fixed_in_version": vm_doc.get("fixed_in_version"),
        "effective_affected_ranges": vm_doc.get("effective_affected_ranges"),
        "tested_versions_added": [
            {"version": r["version"], "status": r["status"], "step": r["step"]}
            for r in bisect_res["tested_order"]
        ],
    }


def invoke_sandbox_batch_for_versions(
    entry_dir: Path,
    versions: list[str],
    *,
    bioc_release: str | None = None,
    cran_snapshot: str | None = None,
    version_bioc_releases: dict[str, str] | None = None,
    version_tarball_urls: dict[str, str] | None = None,
    channel: str = "release",
) -> dict[str, dict[str, Any]]:
    """Run multiple target versions inside a single batched Stage A + Stage B container."""
    from runner.execute_mre import execute_entry_version_batch

    prev_r_img = os.environ.get("ERRATADB_R_IMAGE")
    overrode_img = False
    try:
        if channel == "devel":
            dev_img = os.environ.get("ERRATADB_R_DEVEL_IMAGE", "").strip()
            if dev_img:
                os.environ["ERRATADB_R_IMAGE"] = dev_img
                overrode_img = True
        return execute_entry_version_batch(
            entry_dir,
            versions,
            override_bioc_release=bioc_release,
            override_cran_snapshot=cran_snapshot,
            version_bioc_releases=version_bioc_releases,
            version_tarball_urls=version_tarball_urls,
        )
    finally:
        if overrode_img:
            if prev_r_img is None:
                os.environ.pop("ERRATADB_R_IMAGE", None)
            else:
                os.environ["ERRATADB_R_IMAGE"] = prev_r_img


def _build_git_tarball_url(repo_url: str, sha: str) -> str | None:
    clean_sha = str(sha or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", clean_sha):
        return None
    parsed = urllib.parse.urlparse(str(repo_url or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_GIT_HOSTS:
        return None
    segs = [s for s in parsed.path.rstrip("/").removesuffix(".git").split("/") if s]
    if parsed.hostname == "github.com" and len(segs) >= 2:
        return f"https://github.com/{segs[0]}/{segs[1]}/archive/{clean_sha}.tar.gz"
    if parsed.hostname == "gitlab.com" and len(segs) >= 2:
        repo_name = segs[-1]
        return f"https://gitlab.com/{'/'.join(segs)}/-/archive/{clean_sha}/{repo_name}-{clean_sha}.tar.gz"
    return None


def discover_bioc_devel_versions(
    entry: dict[str, Any],
    *,
    latest_release_version: str | None,
    latest_devel_version: str | None,
    devel_bioc_release: str | None,
    max_commits: int = 80,
) -> list[dict[str, Any]]:
    """Discover all Bioconductor devel versions forward of latest_release_version via shallow git DESCRIPTION history."""
    target = entry.get("target") or {}
    pkg = str(target.get("package") or "").strip()
    repo_url = str(target.get("repo_url") or "").strip()
    if not repo_url and pkg:
        repo_url = f"https://git.bioconductor.org/packages/{pkg}"
    if not repo_url:
        return []
    parsed = urllib.parse.urlparse(repo_url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_GIT_HOSTS:
        return []
    clone_url = repo_url if repo_url.endswith(".git") else f"{repo_url.rstrip('/')}.git"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    found: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="erratadb-devel-hist-") as td:
        repo_dir = Path(td) / "repo"
        cl = subprocess.run(
            ["git", "clone", f"--depth={int(max_commits)}", "--no-checkout", clone_url, str(repo_dir)],
            capture_output=True,
            text=True,
            timeout=DEFAULT_GIT_TIMEOUT,
            env=env,
            check=False,
        )
        if cl.returncode != 0:
            return []
        lg = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "--format=COMMIT %H %aI %s", "-p", "--", "DESCRIPTION"],
            capture_output=True,
            text=True,
            timeout=DEFAULT_GIT_TIMEOUT,
            env=env,
            check=False,
        )
        if lg.returncode != 0:
            return []
        cur_sha = cur_date = cur_subj = ""
        for line in lg.stdout.splitlines():
            if line.startswith("COMMIT "):
                parts = line.split(" ", 3)
                cur_sha = parts[1] if len(parts) > 1 else ""
                cur_date = (parts[2][:10] if len(parts) > 2 else "")
                cur_subj = (parts[3].strip()[:180] if len(parts) > 3 else "")
            elif line.startswith("+Version:"):
                ver = line.split(":", 1)[1].strip()
                if not ver or ver in found:
                    continue
                try:
                    ver_parts = parse_r_version(ver)
                except ValueError:
                    continue
                # Bioconductor devel always uses odd minor versions strictly newer than latest release
                if len(ver_parts) < 2 or (ver_parts[1] % 2) != 1:
                    continue
                if latest_release_version and compare_versions(ver, latest_release_version, "bioconductor") <= 0:
                    continue
                if latest_devel_version and compare_versions(ver, latest_devel_version, "bioconductor") > 0:
                    continue
                tar_url = _build_git_tarball_url(repo_url, cur_sha)
                if not tar_url:
                    continue
                found[ver] = {
                    "version": ver,
                    "commit_sha": cur_sha,
                    "released_at": cur_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cur_date) else None,
                    "commit_subject": cur_subj,
                    "bioc_release": devel_bioc_release,
                    "tarball_url": tar_url,
                }
    ordered = sorted(found.values(), key=lambda c: version_sort_key(str(c["version"]), "bioconductor"))
    return ordered


def _select_forward_candidates(
    candidates: list[dict[str, Any]],
    *,
    first_affected: str,
    already_tested: set[str],
    ecosystem: str,
    max_forward_versions: int,
) -> list[dict[str, Any]]:
    """Return untested candidate releases from first_affected forward through latest (inclusive)."""
    forward = [
        c for c in candidates
        if c.get("version")
        and compare_versions(str(c["version"]), first_affected, ecosystem) >= 0
        and str(c["version"]) not in already_tested
    ]
    if len(forward) <= max_forward_versions:
        return forward
    if max_forward_versions <= 1:
        return [forward[-1]]
    indices = sorted({
        0,
        len(forward) - 1,
        *(round(i * (len(forward) - 1) / (max_forward_versions - 1)) for i in range(max_forward_versions)),
    })
    return [forward[i] for i in indices[:max_forward_versions]]


def populate_forward_entry(
    entry_dir: Path,
    *,
    max_bisect_steps: int = 8,
    max_forward_versions: int = 12,
    max_devel_versions: int = 20,
    include_devel: bool = True,
    dry_run: bool = False,
    registry: RegistryClient | None = None,
    sandbox_runner: Callable[..., dict[str, Any]] | None = None,
    batch_runner: Callable[..., dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Initial-load workflow: find earliest affected version, then batch-populate all forward releases + optional devel."""
    client = registry or RegistryClient()
    entry_yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    eid = str(entry["id"])
    target = entry.get("target") or {}
    pkg = str(target.get("package") or "").strip()
    eco = str(target.get("ecosystem") or "").strip().lower()
    runtime_ver = str((entry.get("reproduction") or {}).get("runtime_version") or "3.12").strip()

    if eco == "pypi":
        candidates = client.get_pypi_compatible_releases(pkg, runtime_python=runtime_ver)
    elif eco == "cran":
        candidates = client.get_cran_history(pkg)
    elif eco == "bioconductor":
        candidates = client.get_bioc_history(pkg, min_release="3.17")
    else:
        raise ValueError(f"populate_forward is not supported for ecosystem {eco!r}")

    vm_doc = load_or_init_version_matrix(entry_dir, entry)
    first_aff = str(vm_doc.get("first_affected_version") or "").strip() or None
    # Also trigger bisection when an untested candidate gap exists between highest reproduced and fixed_in_version
    rel_tested_init = [r for r in (vm_doc.get("tested_versions") or []) if isinstance(r, dict) and r.get("channel") != "devel"]
    tested_set_init = {str(r.get("version")) for r in rel_tested_init if r.get("version")}
    repro_init = sorted([str(r["version"]) for r in rel_tested_init if r.get("status") == "reproduced"], key=lambda v: version_sort_key(v, eco))
    fixed_init = sorted([str(r["version"]) for r in rel_tested_init if r.get("status") == "not_reproduced"], key=lambda v: version_sort_key(v, eco))
    has_unbisected_fix_gap = False
    if repro_init and fixed_init:
        hi_r = repro_init[-1]
        fixes_after_init = [v for v in fixed_init if compare_versions(v, hi_r, eco) > 0]
        if fixes_after_init:
            first_fix_init = fixes_after_init[0]
            has_unbisected_fix_gap = any(
                c.get("version")
                and str(c["version"]) not in tested_set_init
                and compare_versions(str(c["version"]), hi_r, eco) > 0
                and compare_versions(str(c["version"]), first_fix_init, eco) < 0
                for c in candidates
            )
    bisect_summary: dict[str, Any] | None = None
    if (not first_aff) or has_unbisected_fix_gap:
        bisect_summary = backtest_entry(
            entry_dir,
            max_steps=max_bisect_steps,
            dry_run=dry_run,
            registry=client,
            sandbox_runner=sandbox_runner,
        )
        if dry_run:
            first_aff = bisect_summary.get("simulated_first_affected_version") or bisect_summary.get("anchor_version")
        else:
            vm_doc = load_or_init_version_matrix(entry_dir, entry)
            first_aff = str(vm_doc.get("first_affected_version") or "").strip() or None

    already_tested = {
        str(r["version"])
        for r in (vm_doc.get("tested_versions") or [])
        if isinstance(r, dict) and r.get("version") and r.get("channel") != "devel"
    }
    forward_cands = (
        _select_forward_candidates(
            candidates,
            first_affected=first_aff,
            already_tested=already_tested,
            ecosystem=eco,
            max_forward_versions=max_forward_versions,
        )
        if first_aff
        else []
    )

    groups: dict[tuple[str | None, str | None], list[dict[str, Any]]] = {}
    for cand in forward_cands:
        gkey = (cand.get("bioc_release"), cand.get("cran_snapshot"))
        groups.setdefault(gkey, []).append(cand)

    if dry_run:
        return {
            "mode": "populate_forward_dry_run",
            "entry_id": eid,
            "package": pkg,
            "ecosystem": eco,
            "first_affected_version": first_aff,
            "bisect_plan": bisect_summary,
            "forward_candidate_count": len(forward_cands),
            "batch_groups": [
                {
                    "bioc_release": gk[0],
                    "cran_snapshot": gk[1],
                    "versions": [str(c["version"]) for c in gcands],
                }
                for gk, gcands in groups.items()
            ],
            "include_devel": bool(include_devel and eco == "bioconductor"),
        }

    b_runner = batch_runner or invoke_sandbox_batch_for_versions
    now_ts = utc_now_iso()
    new_records: list[dict[str, Any]] = []
    for (b_rel, c_snap), gcands in groups.items():
        vers = [str(c["version"]) for c in gcands]
        ver_bioc_map = {str(c["version"]): str(c["bioc_release"]) for c in gcands if c.get("bioc_release")}
        if b_runner is invoke_sandbox_batch_for_versions:
            batch_out = b_runner(
                entry_dir,
                vers,
                bioc_release=b_rel,
                cran_snapshot=c_snap,
                version_bioc_releases=ver_bioc_map or None,
                channel="release",
            )
        else:
            batch_out = b_runner(entry_dir, vers, bioc_release=b_rel, cran_snapshot=c_snap, channel="release")
        cand_meta_by_ver = {str(c["version"]): c for c in gcands if isinstance(c, dict) and c.get("version")}
        for ver in vers:
            run_res = batch_out.get(ver)
            if not isinstance(run_res, dict):
                continue
            st = classify_version_run(run_res, entry)
            cm = cand_meta_by_ver.get(ver) or {}
            rec_fwd = build_tested_version_record(
                version=ver,
                ecosystem=eco,
                status=st,
                method="backtest_bisect",
                run_result=run_res,
                checked_at=now_ts,
                released_at=cm.get("released_at"),
                bioc_release=cm.get("bioc_release"),
            )
            _detect_expected_value_drift(rec_fwd, (vm_doc.get("tested_versions") or []) + new_records)
            new_records.append(rec_fwd)

    vm_doc = load_or_init_version_matrix(entry_dir, entry)
    if new_records:
        vm_doc["tested_versions"] = merge_tested_versions(vm_doc.get("tested_versions") or [], new_records, eco)
    if candidates:
        vm_doc["latest_upstream_version"] = str(candidates[-1]["version"])
        vm_doc["last_upstream_check_at"] = now_ts

    rel_tested = [r for r in vm_doc["tested_versions"] if isinstance(r, dict) and r.get("channel") != "devel"]
    repro_rel = sorted(
        [str(r["version"]) for r in rel_tested if r.get("status") == "reproduced"],
        key=lambda v: version_sort_key(v, eco),
    )
    not_repro_rel = sorted(
        [
            str(r["version"])
            for r in rel_tested
            if r.get("status") == "not_reproduced" and not bool(r.get("behavior_changed"))
        ],
        key=lambda v: version_sort_key(v, eco),
    )
    if repro_rel:
        vm_doc["first_affected_version"] = repro_rel[0]
        first_aff_ver = repro_rel[0]
        highest_repro = repro_rel[-1]
        # Lower bound is proven ONLY if an older release was confirmed not_reproduced / api_incompatible
        # with no untested candidate between that boundary and first_affected_version, OR first_affected_version
        # is the oldest candidate release in registry history.
        tested_rel_set = {str(r.get("version")) for r in rel_tested if r.get("version")}
        older_clean_rows = sorted(
            [
                (str(r["version"]), str(r.get("status") or ""))
                for r in rel_tested
                if r.get("status") in ("not_reproduced", "api_incompatible")
                and compare_versions(str(r["version"]), first_aff_ver, eco) < 0
            ],
            key=lambda pair: version_sort_key(pair[0], eco),
        )
        oldest_cand = str(candidates[0]["version"]) if candidates and candidates[0].get("version") else None
        # Only treat candidates[0] as a proven lower bound for CRAN (complete 0.x history);
        # Bioconductor (min_release="3.16") and PyPI (cp312 wheels) are truncated views of history.
        lower_bound_proven = bool(
            eco == "cran"
            and oldest_cand
            and compare_versions(first_aff_ver, oldest_cand, eco) <= 0
        )
        lower_bound_status: str | None = "cran_history_start" if lower_bound_proven else None
        if not lower_bound_proven and older_clean_rows:
            highest_clean_before, highest_clean_status = older_clean_rows[-1]
            untested_gap_before = any(
                c.get("version")
                and str(c["version"]) not in tested_rel_set
                and compare_versions(str(c["version"]), highest_clean_before, eco) > 0
                and compare_versions(str(c["version"]), first_aff_ver, eco) < 0
                for c in candidates
            )
            lower_bound_proven = not untested_gap_before
            if lower_bound_proven:
                lower_bound_status = highest_clean_status
        declared_ranges = target.get("affected_version_ranges")
        proven_lower = _resolve_effective_lower_bound(
            first_affected_version=first_aff_ver if lower_bound_proven else None,
            lower_bound_status=lower_bound_status,
            declared_ranges=declared_ranges,
            ecosystem=eco,
        )
        base_ranges = (
            declared_ranges
            if lower_bound_status == "api_incompatible" and proven_lower is None and declared_ranges
            else (vm_doc.get("effective_affected_ranges") or declared_ranges)
        )

        fixes_after = [v for v in not_repro_rel if compare_versions(v, highest_repro, eco) > 0]
        if fixes_after:
            vm_doc["fixed_in_version"] = fixes_after[0]
            vm_doc["open_ended_until_fixed"] = False
            vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
                existing_ranges=base_ranges,
                first_affected_version=proven_lower,
                fixed_in_version=vm_doc["fixed_in_version"],
                open_ended=False,
                ecosystem=eco,
                lower_bound_status=lower_bound_status,
                declared_ranges=declared_ranges,
                fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
            )
        else:
            vm_doc.pop("fixed_in_version", None)
            vm_doc["open_ended_until_fixed"] = True
            vm_doc["effective_affected_ranges"] = tighten_ranges_with_bounds(
                existing_ranges=base_ranges,
                first_affected_version=proven_lower,
                fixed_in_version=None,
                open_ended=True,
                ecosystem=eco,
                lower_bound_status=lower_bound_status,
                declared_ranges=declared_ranges,
                fixed_in_devel_version=vm_doc.get("fixed_in_devel_version"),
            )
    save_version_matrix(entry_dir, vm_doc)

    devel_summary: dict[str, Any] | None = None
    if include_devel and eco == "bioconductor":
        prev_r_img_dev = os.environ.get("ERRATADB_R_IMAGE")
        try:
            dev_img = os.environ.get("ERRATADB_R_DEVEL_IMAGE", "").strip()
            if dev_img:
                os.environ["ERRATADB_R_IMAGE"] = dev_img
            latest_info = client.get_bioc_latest(pkg)
            latest_rel_v = str(latest_info.get("version") or vm_doc.get("latest_upstream_version") or "").strip() or None
            latest_dev_v = str(latest_info.get("devel_version") or "").strip() or None
            dev_bioc_rel = str(latest_info.get("devel_bioc_release") or "").strip() or None
            devel_cands: list[dict[str, Any]] = []
            if latest_dev_v and max_devel_versions > 0:
                try:
                    devel_cands = discover_bioc_devel_versions(
                        entry,
                        latest_release_version=latest_rel_v,
                        latest_devel_version=latest_dev_v,
                        devel_bioc_release=dev_bioc_rel,
                    )
                except Exception:
                    devel_cands = []
            if devel_cands:
                already_dev = {
                    str(r["version"])
                    for r in (vm_doc.get("tested_versions") or [])
                    if isinstance(r, dict) and r.get("version") and r.get("channel") == "devel"
                }
                untested_dev = [c for c in devel_cands if str(c["version"]) not in already_dev]
                if len(untested_dev) > max_devel_versions:
                    idxs = sorted({
                        0,
                        len(untested_dev) - 1,
                        *(round(i * (len(untested_dev) - 1) / max(1, max_devel_versions - 1)) for i in range(max_devel_versions)),
                    })
                    untested_dev = [untested_dev[i] for i in idxs[:max_devel_versions]]
                if untested_dev:
                    dev_vers = [str(c["version"]) for c in untested_dev]
                    dev_tar_map = {str(c["version"]): str(c["tarball_url"]) for c in untested_dev if c.get("tarball_url")}
                    dev_meta_by_v = {str(c["version"]): c for c in untested_dev}
                    if b_runner is invoke_sandbox_batch_for_versions:
                        dev_batch_out = b_runner(
                            entry_dir,
                            dev_vers,
                            bioc_release=dev_bioc_rel,
                            cran_snapshot="latest",
                            version_tarball_urls=dev_tar_map,
                            channel="devel",
                        )
                    else:
                        dev_batch_out = b_runner(
                            entry_dir,
                            dev_vers,
                            bioc_release=dev_bioc_rel,
                            cran_snapshot="latest",
                            channel="devel",
                        )
                    dev_now = utc_now_iso()
                    dev_recs: list[dict[str, Any]] = []
                    vm_doc = load_or_init_version_matrix(entry_dir, entry)
                    for dv in dev_vers:
                        run_res = dev_batch_out.get(dv)
                        if not isinstance(run_res, dict):
                            continue
                        st = classify_version_run(run_res, entry)
                        cm = dev_meta_by_v.get(dv) or {}
                        sha_short = str(cm.get("commit_sha") or "")[:8]
                        subj = str(cm.get("commit_subject") or "").strip()
                        note_txt = f"Devel commit {sha_short}: {subj}" if sha_short and subj else (f"Devel commit {sha_short}" if sha_short else None)
                        d_rec = build_tested_version_record(
                            version=dv,
                            ecosystem=eco,
                            status=st,
                            method="upstream_watch" if dv == latest_dev_v else "backtest_bisect",
                            run_result=run_res,
                            checked_at=dev_now,
                            notes=note_txt,
                            channel="devel",
                            released_at=cm.get("released_at"),
                            bioc_release=dev_bioc_rel,
                        )
                        _detect_expected_value_drift(d_rec, (vm_doc.get("tested_versions") or []) + dev_recs)
                        dev_recs.append(d_rec)
                    if dev_recs:
                        vm_doc["tested_versions"] = merge_tested_versions(
                            vm_doc.get("tested_versions") or [],
                            dev_recs,
                            eco,
                        )
                        vm_doc["latest_devel_version"] = latest_dev_v
                        vm_doc["last_upstream_check_at"] = dev_now
                        dev_rows = [
                            r for r in vm_doc["tested_versions"]
                            if isinstance(r, dict) and r.get("channel") == "devel"
                        ]
                        repro_all = sorted(
                            [str(r["version"]) for r in vm_doc["tested_versions"] if isinstance(r, dict) and r.get("status") == "reproduced"],
                            key=lambda v: version_sort_key(v, eco),
                        )
                        highest_repro_any = repro_all[-1] if repro_all else None
                        first_dev_not_repro = sorted(
                            [
                                str(r["version"])
                                for r in dev_rows
                                if r.get("status") == "not_reproduced"
                                and (highest_repro_any is None or compare_versions(str(r["version"]), highest_repro_any, eco) > 0)
                            ],
                            key=lambda v: version_sort_key(v, eco),
                        )
                        if first_dev_not_repro:
                            vm_doc["fixed_in_devel_version"] = first_dev_not_repro[0]
                        save_version_matrix(entry_dir, vm_doc)
                    devel_summary = {
                        "mode": "bioc_devel_progression",
                        "latest_devel_version": latest_dev_v,
                        "devel_versions_discovered": len(devel_cands),
                        "devel_versions_recorded": [r["version"] for r in dev_recs],
                        "fixed_in_devel_version": vm_doc.get("fixed_in_devel_version"),
                    }
            # Fallback to single latest devel check if git history discovery yielded nothing or missed latest_devel_version
            vm_after_dev = load_or_init_version_matrix(entry_dir, entry)
            dev_tested_set = {
                str(r["version"])
                for r in (vm_after_dev.get("tested_versions") or [])
                if isinstance(r, dict) and r.get("channel") == "devel" and r.get("version")
            }
            if not latest_dev_v or latest_dev_v not in dev_tested_set:
                devel_summary = check_latest_versions(
                    entry_dir.parent.parent,
                    entry_id_filter=eid,
                    run_sandbox=True,
                    registry=client,
                    sandbox_runner=sandbox_runner,
                    channel="devel",
                )
        finally:
            if prev_r_img_dev is None:
                os.environ.pop("ERRATADB_R_IMAGE", None)
            else:
                os.environ["ERRATADB_R_IMAGE"] = prev_r_img_dev

    return {
        "mode": "populate_forward",
        "entry_id": eid,
        "package": pkg,
        "ecosystem": eco,
        "first_affected_version": vm_doc.get("first_affected_version"),
        "fixed_in_version": vm_doc.get("fixed_in_version"),
        "batch_groups_executed": len(groups),
        "forward_versions_recorded": [r["version"] for r in new_records],
        "devel_check": devel_summary,
    }


# ---------------------------------------------------------------------------
# Submode 3: --git-origin (fast read-only git history provenance hint)
# ---------------------------------------------------------------------------


def extract_source_paths(source_locations: list[str] | None) -> list[str]:
    """Extract clean repo-relative file paths from advisory `target.source_locations` entries."""
    paths: list[str] = []
    seen: set[str] = set()
    for raw in source_locations or []:
        s = str(raw or "").strip()
        if not s:
            continue
        file_part = s.split(":", 1)[0].strip()
        if not file_part or file_part.startswith(("/", "-", ":")):
            continue
        if ".." in Path(file_part).parts or not SAFE_SOURCE_PATH_RE.match(file_part):
            continue
        if file_part not in seen:
            seen.add(file_part)
            paths.append(file_part)
    return paths


def _safe_git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["LC_ALL"] = "C"
    return env


def build_readonly_git_clone_cmd(repo_url: str, dest_dir: Path) -> list[str]:
    """Construct a hardened blobless, hookless, redirect-disabled, no-checkout git clone command."""
    return [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "http.followRedirects=false",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.process=",
        "-c",
        "core.symlinks=false",
        "clone",
        "--filter=blob:none",
        "--no-checkout",
        "--quiet",
        "--",
        repo_url,
        str(dest_dir),
    ]


def _run_readonly_git(repo_dir: Path, args: list[str], *, timeout: int = DEFAULT_GIT_TIMEOUT) -> str:
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "http.followRedirects=false",
        "-C",
        str(repo_dir),
        *args,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_safe_git_env(),
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed (exit {proc.returncode}): {proc.stderr.strip()[-500:]}")
    return proc.stdout


def inspect_git_origin_in_repo(
    repo_dir: Path,
    source_locations: list[str],
    *,
    repo_url: str,
    timeout: int = DEFAULT_GIT_TIMEOUT,
) -> dict[str, Any]:
    """Inspect a read-only local/cloned git repository to extract earliest commit & containing tag.

    Explicitly sets ``evidence_kind: "git_history_hint"`` (non-executed provenance hint).
    """
    paths = extract_source_paths(source_locations)
    if not paths:
        raise ValueError("No valid repo-relative source_locations found for git-origin lookup")

    # Query earliest commit for primary source location first (falling back to remaining paths if absent)
    earliest_line = ""
    matched_paths: list[str] = []
    for p in paths:
        out = _run_readonly_git(
            repo_dir,
            ["log", "--reverse", "--format=%H\x1f%cI\x1f%s", "--", p],
            timeout=timeout,
        )
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if lines:
            matched_paths.append(p)
            if not earliest_line:
                earliest_line = lines[0]

    if not earliest_line:
        raise RuntimeError(f"No git history commits matched source_locations {paths!r} in {repo_url}")

    parts = earliest_line.split("\x1f", 2)
    if len(parts) != 3 or not re.match(r"^[0-9a-fA-F]{7,40}$", parts[0]):
        raise RuntimeError(f"Unexpected git log output format: {earliest_line!r}")
    commit_sha, commit_date, commit_subject = parts[0].strip(), parts[1].strip(), parts[2].strip()

    # Map earliest commit to earliest containing git tag (chronological creatordate with version:refname tie-break)
    tag_out = _run_readonly_git(
        repo_dir,
        ["tag", "--contains", commit_sha, "--sort=version:refname", "--sort=creatordate"],
        timeout=timeout,
    )
    tags = [t.strip() for t in tag_out.splitlines() if t.strip()]
    first_tag = tags[0][:128] if tags else None

    result: dict[str, Any] = {
        "repo_url": repo_url,
        "source_locations": matched_paths or paths,
        "earliest_commit_sha": commit_sha,
        "earliest_commit_date": commit_date,
        "earliest_commit_subject": (commit_subject or "(no subject)")[:400],
        "checked_at": utc_now_iso(),
        "evidence_kind": "git_history_hint",
    }
    if first_tag:
        result["first_containing_tag"] = first_tag
    return result


def trace_git_origin(
    entry_dir: Path,
    *,
    write: bool = False,
    timeout: int = DEFAULT_GIT_TIMEOUT,
) -> dict[str, Any]:
    """Perform an SSRF-safe blobless no-checkout clone and inspect git origin for `entry_dir`."""
    entry_yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8"))
    target = entry.get("target") or {}
    repo_url = str(target.get("repo_url") or "").strip()
    if not repo_url:
        raise ValueError(f"Entry {entry.get('id')} has no target.repo_url")

    ok, reason = validate_safe_git_repo_url(repo_url, resolve_dns=True)
    if not ok:
        raise ValueError(f"Blocked unsafe target.repo_url {repo_url!r}: {reason}")

    raw_locs = list(target.get("source_locations") or [])
    paths = extract_source_paths(raw_locs)
    if not paths:
        raise ValueError(f"Entry {entry.get('id')} has no valid target.source_locations")

    with tempfile.TemporaryDirectory(prefix="erratadb-gitorigin-") as tmp_root:
        clone_dir = Path(tmp_root) / "repo"
        clone_cmd = build_readonly_git_clone_cmd(repo_url, clone_dir)
        proc = subprocess.run(
            clone_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_safe_git_env(),
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Read-only git clone failed for {repo_url} (exit {proc.returncode}): {proc.stderr.strip()[-500:]}"
            )
        git_origin = inspect_git_origin_in_repo(
            clone_dir,
            paths,
            repo_url=repo_url,
            timeout=timeout,
        )

    eco = str(target.get("ecosystem") or "").strip().lower()
    pkg = str(target.get("package") or "").strip()
    if eco == "bioconductor" and git_origin.get("earliest_commit_date"):
        inferred = infer_bioc_release_for_commit_date(str(git_origin["earliest_commit_date"]))
        if inferred:
            origin_bioc_rel, origin_rel_date = inferred
            git_origin["origin_bioc_release"] = origin_bioc_rel
            git_origin["origin_release_date"] = origin_rel_date
            if pkg:
                try:
                    views = UpstreamRegistryClient().get_bioc_views(origin_bioc_rel)
                    rec = views.get(pkg.lower())
                    ver = (rec.get("version") or rec.get("Version")) if isinstance(rec, dict) else None
                    if ver:
                        git_origin["origin_version"] = str(ver).strip()[:64]
                except Exception:
                    pass

    if write:
        vm_doc = load_or_init_version_matrix(entry_dir, entry)
        vm_doc["git_origin"] = git_origin
        save_version_matrix(entry_dir, vm_doc)

    return {
        "entry_id": str(entry["id"]),
        "wrote_version_matrix": bool(write),
        "git_origin": git_origin,
    }


def tighten_entry_affected_ranges(entry_dir: Path, vm_doc: dict[str, Any]) -> list[str] | None:
    """Tighten target.affected_version_ranges in entry.yaml from verified version_matrix.yaml bounds."""
    eff = [str(x).strip() for x in (vm_doc.get("effective_affected_ranges") or []) if str(x).strip()]
    if not eff or eff == ["*"]:
        return None
    entry_yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    raw = entry_yaml_path.read_text(encoding="utf-8")
    entry = yaml.safe_load(raw) or {}
    cur = [str(x).strip() for x in ((entry.get("target") or {}).get("affected_version_ranges") or []) if str(x).strip()]
    if cur == eff:
        return eff
    # Replace affected_version_ranges block cleanly (supports block 2/4-space lists and inline ["*"] syntax)
    replacement = "  affected_version_ranges:\n" + "".join(f'    - "{r}"\n' for r in eff)
    pat_block = re.compile(r"(?m)^  affected_version_ranges:\s*\n(?:[ \t]+- .*\n)+")
    pat_inline = re.compile(r"(?m)^  affected_version_ranges:\s*\[[^\n]*\]\s*\n")
    if pat_block.search(raw):
        updated = pat_block.sub(replacement, raw, count=1)
        entry_yaml_path.write_text(updated, encoding="utf-8")
        return eff
    if pat_inline.search(raw):
        updated = pat_inline.sub(replacement, raw, count=1)
        entry_yaml_path.write_text(updated, encoding="utf-8")
        return eff
    return None


def backfill_entry_for_ingestion(
    entry_dir: Path,
    *,
    max_bisect_steps: int = 8,
    max_forward_versions: int = 12,
    max_devel_versions: int = 20,
    include_devel: bool = True,
    tighten_entry_ranges: bool = False,
    dry_run: bool = False,
    registry: RegistryClient | None = None,
    sandbox_runner: Callable[..., dict[str, Any]] | None = None,
    batch_runner: Callable[..., dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Standard-ingestion version backfill: git_origin + before/after bisection + forward sweep + optional range tightening."""
    entry_yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    entry = yaml.safe_load(entry_yaml_path.read_text(encoding="utf-8")) or {}
    eid = str(entry.get("id") or entry_dir.name)
    target = entry.get("target") or {}
    eco = str(target.get("ecosystem") or "").strip().lower()

    git_res: dict[str, Any] | None = None
    git_err: str | None = None
    vm_existing = load_or_init_version_matrix(entry_dir, entry)
    existing_go = vm_existing.get("git_origin") if isinstance(vm_existing, dict) else None
    needs_go_refresh = not existing_go or (eco == "bioconductor" and not (isinstance(existing_go, dict) and existing_go.get("origin_version")))
    if target.get("repo_url") and extract_source_paths(target.get("source_locations")) and needs_go_refresh:
        if dry_run:
            git_res = {"status": "planned_git_origin", "repo_url": target.get("repo_url")}
        else:
            try:
                git_res = trace_git_origin(entry_dir, write=True)
            except Exception as exc:
                git_err = str(exc)

    pop_res: dict[str, Any] | None = None
    pop_err: str | None = None
    if eco in ("pypi", "cran", "bioconductor"):
        try:
            pop_res = populate_forward_entry(
                entry_dir,
                max_bisect_steps=max_bisect_steps,
                max_forward_versions=max_forward_versions,
                max_devel_versions=max_devel_versions,
                include_devel=include_devel,
                dry_run=dry_run,
                registry=registry,
                sandbox_runner=sandbox_runner,
                batch_runner=batch_runner,
            )
        except Exception as exc:
            pop_err = str(exc)

    tightened: list[str] | None = None
    if tighten_entry_ranges and not dry_run:
        vm_final = load_or_init_version_matrix(entry_dir, entry)
        tightened = tighten_entry_affected_ranges(entry_dir, vm_final)

    return {
        "mode": "backfill_ingestion",
        "entry_id": eid,
        "ecosystem": eco,
        "dry_run": dry_run,
        "git_origin": git_res,
        "git_origin_error": git_err,
        "populate_forward": pop_res,
        "populate_forward_error": pop_err,
        "tightened_affected_version_ranges": tightened,
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ErrataDB upstream version watcher, O(log2 N) backtest bisector, and read-only git-origin tracer."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check-latest",
        nargs="?",
        const=str(ROOT / "entries"),
        default=None,
        metavar="ENTRIES_ROOT",
        help="Check official PyPI/CRAN/Bioconductor APIs for newer untested releases across open advisories.",
    )
    mode.add_argument(
        "--backtest",
        default=None,
        metavar="ENTRY_DIR",
        help="Run O(log2 N) binary-search version bisection over historical releases for an entry directory.",
    )
    mode.add_argument(
        "--populate-forward",
        default=None,
        metavar="ENTRY_DIR",
        help="Find earliest affected version (if not already proven), then batch-populate all forward releases in single-container sweeps + optional devel.",
    )
    mode.add_argument(
        "--git-origin",
        default=None,
        metavar="ENTRY_DIR",
        help="Run fast read-only blobless git-history provenance tracer for an entry directory.",
    )
    mode.add_argument(
        "--backfill-ingestion",
        default=None,
        metavar="ENTRY_DIR",
        help="Standard ingestion backfill: git_origin + before/after bisection + forward sweep + optional entry.yaml range tightening.",
    )
    parser.add_argument(
        "--tighten-entry-ranges",
        action="store_true",
        help="With --backfill-ingestion: tighten target.affected_version_ranges in entry.yaml from verified bounds.",
    )

    parser.add_argument(
        "--entry-id",
        default=None,
        help="Optional advisory ID filter for --check-latest (e.g. EDB-2026-0001).",
    )
    parser.add_argument(
        "--run-sandbox",
        action="store_true",
        help="With --check-latest: execute runner/execute_mre.py --override-target-version on newer untested releases and update version_matrix.yaml.",
    )
    parser.add_argument(
        "--channel",
        choices=("release", "devel", "both"),
        default="release",
        help="With --check-latest: upstream channel to check (release, devel, or both; default: release).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=8,
        help="Maximum sandbox probe steps for --backtest / --populate-forward (default: 8).",
    )
    parser.add_argument(
        "--max-forward-versions",
        type=int,
        default=12,
        help="With --populate-forward: maximum untested forward releases to sweep in batched containers (default: 12).",
    )
    parser.add_argument(
        "--max-devel-versions",
        type=int,
        default=20,
        help="With --populate-forward / --backfill-ingestion: maximum Bioconductor devel versions forward of latest release to sweep in a batch container (default: 20).",
    )
    parser.add_argument(
        "--no-devel",
        action="store_true",
        help="With --populate-forward: skip checking Bioconductor devel track after populating releases.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --backtest: print the deterministic bisection plan without invoking Docker or writing files.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="With --git-origin: persist git_origin hint into entry's version_matrix.yaml.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.entry_id and not SAFE_ENTRY_ID_RE.match(args.entry_id.strip()):
        print(f"ERROR: Invalid --entry-id format: {args.entry_id!r}", file=sys.stderr)
        return 2

    if args.check_latest is not None:
        out = check_latest_versions(
            Path(args.check_latest),
            entry_id_filter=args.entry_id.strip() if args.entry_id else None,
            run_sandbox=args.run_sandbox,
            channel=args.channel,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.backtest is not None:
        if args.max_steps < 1 or args.max_steps > 32:
            print("ERROR: --max-steps must be between 1 and 32.", file=sys.stderr)
            return 2
        out = backtest_entry(
            Path(args.backtest),
            max_steps=args.max_steps,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.populate_forward is not None:
        if args.max_steps < 1 or args.max_steps > 32:
            print("ERROR: --max-steps must be between 1 and 32.", file=sys.stderr)
            return 2
        if args.max_forward_versions < 1 or args.max_forward_versions > 50:
            print("ERROR: --max-forward-versions must be between 1 and 50.", file=sys.stderr)
            return 2
        out = populate_forward_entry(
            Path(args.populate_forward),
            max_bisect_steps=args.max_steps,
            max_forward_versions=args.max_forward_versions,
            max_devel_versions=args.max_devel_versions,
            include_devel=not args.no_devel,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.git_origin is not None:
        out = trace_git_origin(
            Path(args.git_origin),
            write=args.write,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.backfill_ingestion is not None:
        out = backfill_entry_for_ingestion(
            Path(args.backfill_ingestion),
            max_bisect_steps=args.max_steps,
            max_forward_versions=args.max_forward_versions,
            max_devel_versions=args.max_devel_versions,
            include_devel=not args.no_devel,
            tighten_entry_ranges=args.tighten_entry_ranges,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, indent=2))
        if out.get("populate_forward_error"):
            print(f"ERROR: populate_forward failed: {out['populate_forward_error']}", file=sys.stderr)
            return 1
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
