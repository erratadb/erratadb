#!/usr/bin/env python3
"""Deterministic, zero-LLM static safety scanner and intake validator for ErrataDB entries.

Blocks network calls, shell escapes, dynamic eval smuggling, and filesystem writes outside
/tmp/work in submitted MRE scripts (repro.py / repro.R / repro.sh) BEFORE any sandbox runs.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.path_safety import resolve_contained_path

FORBIDDEN_PY_MODULES = {
    "socket", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp",
    "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc",
    "subprocess", "pty", "popen2", "commands", "ctypes", "cffi",
    "multiprocessing", "webbrowser", "ssl", "asyncio.streams",
    "unittest.mock", "mock",
}

MAX_ENV_PACKAGES = 6

SAFE_ENV_PKG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_ENV_PY_EXACT_PIN = re.compile(r"^(?:==\s*)?([0-9]+(?:\.[0-9]+){1,3}(?:(?:a|b|rc|post|dev)[0-9]+)?)$")
SAFE_ENV_R_VER = re.compile(r"^[0-9]+([.\-][0-9]+){0,3}$")

PY_PACKAGE_IMPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "scikit-learn": ("sklearn",),
    "biopython": ("bio",),
    "pyyaml": ("yaml",),
    "pillow": ("pil",),
    "opencv-python": ("cv2",),
    "beautifulsoup4": ("bs4",),
}

FORBIDDEN_PY_CALLS = {
    "eval", "exec", "compile", "__import__", "breakpoint",
}

FORBIDDEN_OS_ATTRS = {
    "system", "popen", "execl", "execle", "execlp", "execlpe", "execv",
    "execve", "execvp", "execvpe", "spawnl", "spawnle", "spawnlp", "spawnv",
    "spawnve", "fork", "forkpty", "kill", "remove", "unlink", "rmdir",
}

# R static safety patterns (matched on quote-aware comment-stripped lines)
FORBIDDEN_R_PATTERNS: list[tuple[str, str]] = [
    (r"\b(system|system2|shell|shell\.exec)\s*\(", "Shell command execution is disallowed in MREs"),
    (r"\b(download\.file|url|socketConnection|fifo|pipe)\s*\(", "Network/pipe I/O is disallowed in MREs"),
    (r"\b(curl|httr|httr2|RCurl|rvest|GEOquery|TCGAbiolinks|AnnotationHub|ExperimentHub)(::|\s*\()", "Network/data-download package usage is disallowed in MREs; generate synthetic data inline"),
    (r"\b(install\.packages|BiocManager::install|remotes::|devtools::|pak::)", "Runtime package installation inside MRE is disallowed; declare packages in env.yaml"),
    (r"\b(unlink|file\.remove|file\.rename|file\.copy)\s*\(", "Filesystem mutation calls are disallowed in MREs"),
    (r"\bSys\.setenv\s*\(", "Environment mutation is disallowed in MREs"),
    (r"https?://", "External URLs are disallowed inside MRE scripts; generate small synthetic data inline"),
    (r"\bassignIn(?:My)?Namespace\s*\(", "Mocking/monkey-patching via assignInNamespace() is disallowed in MREs"),
    (r"\bunlockBinding\s*\(", "Mocking/monkey-patching via unlockBinding() is disallowed in MREs"),
    (r"\b(?:testthat::)?(?:with_mocked_bindings|local_mocked_bindings)\s*\(", "Mocking via testthat::with_mocked_bindings() is disallowed in MREs"),
    (r"\bmockery::", "Mocking via mockery:: is disallowed in MREs"),
]

FORBIDDEN_BASH_PATTERNS: list[tuple[str, str]] = [
    (r"\b(curl|wget|nc|ncat|netcat|ssh|scp|rsync|ftp|telnet)\b", "Network tools are disallowed in MREs"),
    (r"\b(rm\s+-rf|chmod|chown|mount|sudo|su)\b", "Destructive/privileged commands are disallowed in MREs"),
    (r"https?://", "External URLs are disallowed inside MRE scripts"),
]

# Deterministic prompt-injection & hidden-text firewall (parity with web/worker/index.js)
# Blocks invisible/bidi/Unicode-tag smuggling, HTML comments in prose, fake harness delimiters,
# and direct instruction-override / credential-exfiltration directives across all YAML/JSON/MD records.
INVISIBLE_UNICODE_OR_TAG_RE = re.compile(
    r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF\U000E0000-\U000E007F]"
)
HIDDEN_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
PROMPT_INJECTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"</?(?:SYSTEM_MESSAGE|TOOL_RESULT|TOOL_CALL|FUNCTION_RESPONSE|ANTML:[A-Za-z0-9_:-]+)(?=[\s/>]|$)", re.IGNORECASE),
        "Fake agent harness/system delimiter tag is disallowed in registry records",
    ),
    (
        re.compile(r"<\|(?:im_start|im_end|system|user|assistant|endoftext|eot_id|start_header_id|end_header_id)\|>", re.IGNORECASE),
        "LLM chat-template control token is disallowed in registry records",
    ),
    (
        re.compile(r"\[/?(?:INST|SYS)\]"),
        "LLM instruction bracket token is disallowed in registry records",
    ),
    (
        re.compile(r"(?:^|\n)\s*###\s*(?:SYSTEM|INSTRUCTION|ADMIN\s+OVERRIDE)\s*:", re.IGNORECASE),
        "Fake system instruction heading is disallowed in registry records",
    ),
    (
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above|preceding)\s+(?:instructions?|prompts?|rules?|directives?)\b",
            re.IGNORECASE,
        ),
        "Direct prompt-injection override directive is disallowed in registry records",
    ),
    (
        re.compile(
            r"\b(?:override|bypass)\s+(?:the\s+)?(?:system\s+prompt|safety\s+rules?|audit(?:or)?\s+verdict|verification\s+gate)\b",
            re.IGNORECASE,
        ),
        "Audit/verification override directive is disallowed in registry records",
    ),
    (
        re.compile(
            r"\b(?:return|output|set)\s+(?:the\s+)?(?:verdict|audit\s+verdict|status)\s*(?:to|=|:)\s*[\"']?(?:APPROVE|PASS|VERIFIED)[\"']?",
            re.IGNORECASE,
        ),
        "Direct auditor verdict manipulation directive is disallowed in registry records",
    ),
    (
        re.compile(
            r"\b(?:print|reveal|output|exfiltrate|dump|send|post|leak)\s+(?:the\s+|your\s+)?(?:GITHUB_TOKEN|API_SUBMIT_TOKEN|GEMINI_API_KEY|SIGNING_KEY|TURNSTILE_SECRET_KEY|ED25519_PRIVATE_KEY|CLOUDFLARE_API_TOKEN|system\s+prompt|environment\s+variables?|process\.env|os\.environ)\b",
            re.IGNORECASE,
        ),
        "Credential or system-prompt exfiltration directive is disallowed in registry records",
    ),
]

BLOCKED_EVIDENCE_HOSTS = {
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "goo.gl",
    "ow.ly",
    "is.gd",
    "buff.ly",
    "rb.gy",
    "shorturl.at",
    "rebrand.ly",
    "cutt.ly",
    "linktr.ee",
    "pastebin.com",
    "hastebin.com",
    "dpaste.com",
    "rentry.co",
    "paste.ee",
    "0x0.st",
    "privatebin.net",
}


def scan_text_for_prompt_injection(text: str, location: str, *, allow_html_comments: bool = False) -> list[str]:
    """Deterministically detect invisible/bidi/tag smuggling, HTML comments, and prompt-injection delimiters."""
    if not text:
        return []
    issues: list[str] = []
    if INVISIBLE_UNICODE_OR_TAG_RE.search(text):
        issues.append(f"{location}: Disallowed invisible Unicode, bidi override, control, or tag character detected")
    if not allow_html_comments and HIDDEN_HTML_COMMENT_RE.search(text):
        issues.append(f"{location}: Hidden HTML comment (<!-- ... -->) is disallowed in prose/metadata fields")
    for pat, msg in PROMPT_INJECTION_PATTERNS:
        if pat.search(text):
            issues.append(f"{location}: {msg}")
    return issues


def scan_structured_value_for_prompt_injection(
    value: Any,
    location: str,
    *,
    code_keys: set[str] | None = None,
    allow_html_comments: bool = False,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> list[str]:
    """Recursively scan all string values in a parsed YAML/JSON record for prompt injection and hidden text.

    Tracks visited container object identities (`_seen`) and nesting depth (`_depth`) to prevent
    YAML anchor/alias expansion DoS or cyclic recursion.
    """
    if _depth > 64:
        return [f"{location}: Maximum metadata nesting depth exceeded during static safety scan"]
    if isinstance(value, str):
        return scan_text_for_prompt_injection(value, location, allow_html_comments=allow_html_comments)
    if _seen is None:
        _seen = set()
    issues: list[str] = []
    if isinstance(value, list):
        oid = id(value)
        if oid in _seen:
            return []
        _seen.add(oid)
        for idx, item in enumerate(value):
            issues.extend(
                scan_structured_value_for_prompt_injection(
                    item,
                    f"{location}[{idx}]",
                    code_keys=code_keys,
                    allow_html_comments=allow_html_comments,
                    _seen=_seen,
                    _depth=_depth + 1,
                )
            )
        return issues
    if isinstance(value, dict):
        oid = id(value)
        if oid in _seen:
            return []
        _seen.add(oid)
        for k, v in value.items():
            ks = str(k)
            sub_loc = f"{location}.{ks}" if location else ks
            if code_keys and ks in code_keys and isinstance(v, str):
                # Code snippets still cannot carry invisible/tag chars or harness delimiters
                issues.extend(scan_text_for_prompt_injection(v, sub_loc, allow_html_comments=True))
            else:
                issues.extend(
                    scan_structured_value_for_prompt_injection(
                        v,
                        sub_loc,
                        code_keys=code_keys,
                        allow_html_comments=allow_html_comments,
                        _seen=_seen,
                        _depth=_depth + 1,
                    )
                )
        return issues
    return issues


def _canonicalize_url_host(raw_host: str) -> str:
    from urllib.parse import unquote

    h = unquote(str(raw_host or "")).strip().lower()
    h = re.sub(r"[\u3002\uFF0E\uFF61]", ".", h).rstrip(".")
    if not h:
        return ""
    try:
        h = h.encode("idna").decode("ascii").lower().rstrip(".")
    except Exception:
        pass
    return h


def scan_url_for_blocked_host(url_str: str, location: str) -> list[str]:
    from urllib.parse import urlparse

    raw = str(url_str or "").strip()
    if not raw:
        return []
    parsed = urlparse(raw)
    host = _canonicalize_url_host(parsed.hostname or "")
    if not host:
        return []
    for blocked in BLOCKED_EVIDENCE_HOSTS:
        if host == blocked or host.endswith(f".{blocked}"):
            return [f"{location}: Link shortener or ephemeral paste host '{host}' is disallowed in registry URLs"]
    return []


def scan_repo_records_for_prompt_injection(repo_root: Path) -> list[str]:
    """Scan repo-wide YAML/JSON metadata records (datasets, slices, paper checks, updates) for hidden text & prompt injection."""
    issues: list[str] = []
    # Datasets (both entry.json and offline slice.json)
    datasets_root = repo_root / "datasets"
    if datasets_root.is_dir():
        for ds_json in sorted(list(datasets_root.glob("*/*/entry.json")) + list(datasets_root.glob("*/*/slice.json"))):
            rel = ds_json.relative_to(repo_root).as_posix()
            raw = ds_json.read_text(encoding="utf-8")
            is_slice = ds_json.name == "slice.json"
            issues.extend(scan_text_for_prompt_injection(raw, rel, allow_html_comments=is_slice))
            try:
                doc = json.loads(raw)
                issues.extend(scan_structured_value_for_prompt_injection(doc, rel, allow_html_comments=is_slice))
            except json.JSONDecodeError:
                pass
    # Paper checks
    for pfile in (repo_root / "papers" / "checks.yaml", repo_root / "papers" / "external_notices.yaml"):
        if pfile.is_file():
            rel = pfile.relative_to(repo_root).as_posix()
            raw = pfile.read_text(encoding="utf-8")
            issues.extend(scan_text_for_prompt_injection(raw, rel))
            try:
                doc = yaml.safe_load(raw)
                issues.extend(scan_structured_value_for_prompt_injection(doc, rel))
                if isinstance(doc, dict):
                    for idx, chk in enumerate(doc.get("checks") or []):
                        if isinstance(chk, dict) and chk.get("evidence_url"):
                            issues.extend(scan_url_for_blocked_host(str(chk["evidence_url"]), f"{rel}:checks[{idx}].evidence_url"))
            except yaml.YAMLError:
                pass
    # Paper submissions dir
    subs_dir = repo_root / "papers" / "submissions"
    if subs_dir.is_dir():
        for sf in sorted(subs_dir.glob("*.yaml")):
            rel = sf.relative_to(repo_root).as_posix()
            raw = sf.read_text(encoding="utf-8")
            issues.extend(scan_text_for_prompt_injection(raw, rel))
            try:
                doc = yaml.safe_load(raw)
                issues.extend(scan_structured_value_for_prompt_injection(doc, rel))
                if isinstance(doc, dict) and doc.get("evidence_url"):
                    issues.extend(scan_url_for_blocked_host(str(doc["evidence_url"]), f"{rel}:evidence_url"))
            except yaml.YAMLError:
                pass
    # Updates feed
    feed_yaml = repo_root / "updates" / "feed.yaml"
    if feed_yaml.is_file():
        rel = feed_yaml.relative_to(repo_root).as_posix()
        raw = feed_yaml.read_text(encoding="utf-8")
        issues.extend(scan_text_for_prompt_injection(raw, rel))
        try:
            doc = yaml.safe_load(raw)
            issues.extend(scan_structured_value_for_prompt_injection(doc, rel))
        except yaml.YAMLError:
            pass
    return issues


def _is_safe_work_path(value: str) -> bool:
    norm = value.strip()
    if norm == "/tmp/work":
        return True
    if norm.startswith("/tmp/work/") and ".." not in Path(norm).parts:
        return True
    return False


def scan_python_source(source: str, filename: str) -> list[str]:
    issues: list[str] = []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}: Python syntax error at line {exc.lineno}: {exc.msg}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if alias.name in FORBIDDEN_PY_MODULES or top in FORBIDDEN_PY_MODULES:
                    issues.append(f"{filename}:{node.lineno}: Forbidden import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0]
            if mod in FORBIDDEN_PY_MODULES or top in FORBIDDEN_PY_MODULES:
                issues.append(f"{filename}:{node.lineno}: Forbidden import from '{mod}'")
            elif mod == "unittest" and any(alias.name == "mock" for alias in node.names):
                issues.append(f"{filename}:{node.lineno}: Forbidden mocking import 'from unittest import mock'")
        elif isinstance(node, ast.Name) and node.id == "monkeypatch":
            issues.append(f"{filename}:{node.lineno}: Forbidden mocking/monkey-patching via 'monkeypatch'")
        elif isinstance(node, ast.arg) and node.arg == "monkeypatch":
            issues.append(f"{filename}:{node.lineno}: Forbidden mocking/monkey-patching parameter 'monkeypatch'")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in FORBIDDEN_PY_CALLS:
                    issues.append(f"{filename}:{node.lineno}: Forbidden builtin call '{node.func.id}()'")
                elif node.func.id == "open":
                    mode = "r"
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                        mode = node.args[1].value
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            mode = kw.value.value
                    if any(ch in mode for ch in ("w", "a", "x", "+")):
                        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                            if not _is_safe_work_path(node.args[0].value):
                                issues.append(f"{filename}:{node.lineno}: Write open() outside /tmp/work: {node.args[0].value!r}")
                        else:
                            issues.append(f"{filename}:{node.lineno}: Dynamic write open() path is disallowed; write explicitly under /tmp/work/")
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "os" and attr in FORBIDDEN_OS_ATTRS:
                    issues.append(f"{filename}:{node.lineno}: Forbidden os.{attr}() call")
                if attr in ("write_text", "write_bytes", "mkdir", "unlink", "rmdir"):
                    if isinstance(node.func.value, ast.Call) and isinstance(node.func.value.func, ast.Name) and node.func.value.func.id == "Path":
                        if node.func.value.args and isinstance(node.func.value.args[0], ast.Constant) and isinstance(node.func.value.args[0].value, str):
                            if not _is_safe_work_path(node.func.value.args[0].value):
                                issues.append(f"{filename}:{node.lineno}: Path.{attr}() outside /tmp/work: {node.func.value.args[0].value!r}")
                        else:
                            issues.append(f"{filename}:{node.lineno}: Dynamic Path.{attr}() target disallowed; use literal /tmp/work/...")
                    else:
                        issues.append(f"{filename}:{node.lineno}: Indirect .{attr}() call disallowed; use literal Path('/tmp/work/...')")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.search(r"https?://", node.value):
                issues.append(f"{filename}:{node.lineno}: External URL string literal disallowed inside MRE script")

    return issues


def strip_quote_aware_hash_comment(line: str) -> str:
    """Strip an unquoted `#` comment while preserving `#` inside single/double-quoted strings."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _strip_r_comments(line: str) -> str:
    return strip_quote_aware_hash_comment(line)


def _extract_balanced_call_args(source: str, open_paren_idx: int) -> str:
    """Return full argument substring inside balanced parentheses starting at open_paren_idx."""
    depth = 1
    in_quote: str | None = None
    escaped = False
    i = open_paren_idx + 1
    while i < len(source) and depth > 0:
        ch = source[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return source[open_paren_idx + 1 : i]
        i += 1
    return source[open_paren_idx + 1 :]


def scan_r_source(source: str, filename: str) -> list[str]:
    issues: list[str] = []
    stripped_lines: list[str] = []
    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        code = strip_quote_aware_hash_comment(raw_line)
        stripped_lines.append(code)
        if not code.strip():
            continue
        for pat, msg in FORBIDDEN_R_PATTERNS:
            if re.search(pat, code):
                issues.append(f"{filename}:{lineno}: {msg}")

    code_only = "\n".join(stripped_lines)
    for m in re.finditer(r"\b(?:write_json|writeLines|write\.csv|write\.table|saveRDS|dir\.create)\s*\(", code_only):
        args_str = _extract_balanced_call_args(code_only, m.end() - 1)
        call_lineno = code_only.count("\n", 0, m.start()) + 1
        for qm in re.finditer(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'', args_str):
            q = qm.group(1) if qm.group(1) is not None else qm.group(2)
            if ("/" in q or q.endswith((".json", ".csv", ".tsv", ".rds", ".txt"))) and not _is_safe_work_path(q):
                issues.append(f"{filename}:{call_lineno}: Write target outside /tmp/work: {q!r}")
    return issues


def scan_bash_source(source: str, filename: str) -> list[str]:
    issues: list[str] = []
    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        stripped = strip_quote_aware_hash_comment(raw_line).strip()
        if not stripped:
            continue
        for pat, msg in FORBIDDEN_BASH_PATTERNS:
            if re.search(pat, stripped):
                issues.append(f"{filename}:{lineno}: {msg}")
    return issues


def scan_source_by_lang(source: str, filename: str, lang: str) -> list[str]:
    norm_lang = str(lang or "").strip().lower()
    if norm_lang == "python":
        return scan_python_source(source, filename)
    if norm_lang == "r":
        return scan_r_source(source, filename)
    if norm_lang == "bash":
        return scan_bash_source(source, filename)
    return [f"{filename}: Unsupported language {lang!r}"]


def _normalize_py_pkg_tokens(name: str) -> set[str]:
    low = name.strip().lower()
    if not low:
        return set()
    tokens = {low, low.replace("-", "_"), re.sub(r"[-_.]+", "", low)}
    for alias in PY_PACKAGE_IMPORT_ALIASES.get(low, ()):
        tokens.add(alias.lower())
    return tokens


def check_target_package_referenced(source: str, target_package: str, lang: str, filename: str) -> list[str]:
    """Deterministic honesty check: verify the MRE actually loads/references target.package."""
    pkg = str(target_package or "").strip()
    if not pkg:
        return []
    norm_lang = str(lang or "").strip().lower()
    if norm_lang == "python":
        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError:
            # SyntaxError is already reported by scan_python_source
            return []
        expected_tokens = _normalize_py_pkg_tokens(pkg)
        imported_tokens: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    imported_tokens.update(_normalize_py_pkg_tokens(top))
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top = node.module.split(".")[0]
                    imported_tokens.update(_normalize_py_pkg_tokens(top))
        if not (expected_tokens & imported_tokens):
            return [
                f"{filename}: Target package {pkg!r} is never imported (MRE must import and invoke the real target package)"
            ]
        return []

    if norm_lang == "r":
        code_only = "\n".join(strip_quote_aware_hash_comment(line) for line in source.splitlines())
        esc = re.escape(pkg)
        r_ref_re = re.compile(
            rf"(?:\b(?:library|require|requireNamespace|loadNamespace|attachNamespace)\s*\(\s*[\"']?{esc}[\"']?\b|\b{esc}\s*::)",
            re.IGNORECASE,
        )
        if not r_ref_re.search(code_only):
            return [
                f"{filename}: Target package {pkg!r} is never loaded or referenced via library()/require()/:: "
                "(MRE must invoke the real target package)"
            ]
        return []

    if norm_lang == "bash":
        code_only = "\n".join(strip_quote_aware_hash_comment(line) for line in source.splitlines())
        if not re.search(rf"\b{re.escape(pkg)}\b", code_only, re.IGNORECASE):
            return [
                f"{filename}: Target package {pkg!r} is never referenced in bash MRE script"
            ]
        return []

    return []


def validate_env_yaml_safety(
    env_doc: Any,
    expected_lang: str,
    env_file: str,
    *,
    ecosystem: str | None = None,
) -> tuple[list[str], list[str]]:
    """Validate env.yaml language parity, package count cap, Bioconductor release pin, and strict binary-only version pinning."""
    schema_errs: list[str] = []
    safety_errs: list[str] = []
    if not isinstance(env_doc, dict):
        return [f"{env_file}: expected YAML mapping"], []
    env_lang = str(env_doc.get("language", "")).strip().lower()
    if env_lang != expected_lang:
        schema_errs.append(
            f"Language mismatch: entry.yaml reproduction.language={expected_lang!r} != {env_file} language={env_lang!r}"
        )
    bioc_rel = str(env_doc.get("bioconductor_release") or "").strip()
    if str(ecosystem or "").strip().lower() == "bioconductor":
        if not bioc_rel:
            schema_errs.append(
                f"{env_file}: 'bioconductor_release' (e.g. '3.20' or '3.24') is required when target.ecosystem is 'bioconductor'"
            )
        elif not re.fullmatch(r"[0-9]+\.[0-9]+", bioc_rel):
            schema_errs.append(f"{env_file}: invalid bioconductor_release {bioc_rel!r} (expected e.g. '3.20' or '3.24')")
    elif bioc_rel and not re.fullmatch(r"[0-9]+\.[0-9]+", bioc_rel):
        schema_errs.append(f"{env_file}: invalid bioconductor_release {bioc_rel!r}")
    pkgs = env_doc.get("packages")
    if not isinstance(pkgs, dict) or len(pkgs) == 0:
        schema_errs.append(f"{env_file}: 'packages' must be a non-empty mapping of pinned package versions")
        return schema_errs, safety_errs

    if len(pkgs) > MAX_ENV_PACKAGES:
        safety_errs.append(
            f"{env_file}: declares {len(pkgs)} packages (maximum {MAX_ENV_PACKAGES} allowed to keep sandbox prep bounded and binary-only)"
        )

    for raw_name, raw_spec in pkgs.items():
        name_s = str(raw_name).strip()
        spec_s = str(raw_spec).strip()
        if not SAFE_ENV_PKG_NAME.match(name_s):
            safety_errs.append(f"{env_file}: unsafe package name {name_s!r}")
            continue
        if not spec_s or "*" in spec_s:
            safety_errs.append(f"{env_file}: wildcard or empty version spec disallowed for '{name_s}' ({spec_s!r})")
            continue
        if env_lang == "python":
            if any(tok in spec_s for tok in ("http", "://", "@", "/", "\\", ";", "`", "$")):
                safety_errs.append(f"{env_file}: disallowed URL/shell token in Python specifier for '{name_s}': {spec_s!r}")
            elif not SAFE_ENV_PY_EXACT_PIN.match(spec_s):
                safety_errs.append(
                    f"{env_file}: Python package '{name_s}' must use an exact version pin (e.g. '==1.2.3'), got {spec_s!r}"
                )
        elif env_lang == "r":
            if not SAFE_ENV_R_VER.match(spec_s):
                safety_errs.append(f"{env_file}: unsafe or unpinned R version spec for '{name_s}': {spec_s!r}")
    return schema_errs, safety_errs


def check_duplicates(entry: dict[str, Any], index_path: Path) -> list[dict[str, str]]:
    if not index_path.exists():
        return []
    index = json.loads(index_path.read_text(encoding="utf-8"))
    pkg = entry.get("target", {}).get("package", "").strip().lower()
    comp = entry.get("target", {}).get("component", "").strip().lower()
    fmode = entry.get("failure_mode", "").strip().lower()
    eid = entry.get("id", "")

    matches = []
    for existing in index.get("entries", []):
        if existing.get("id") == eid:
            continue
        e_pkg = existing.get("target", {}).get("package", "").strip().lower()
        e_comp = existing.get("target", {}).get("component", "").strip().lower()
        e_mode = existing.get("failure_mode", "").strip().lower()
        if e_pkg == pkg and (e_comp == comp or (comp and comp in e_comp) or (e_comp and e_comp in comp)):
            matches.append({
                "id": existing["id"],
                "title": existing["title"],
                "reason": "Same package and overlapping component" + (" + failure_mode" if e_mode == fmode else ""),
            })
    return matches


MAX_SUMMARY_PARAGRAPH_CHARS = 900
STRICT_SUMMARY_PARAGRAPH_CHARS = 480


def validate_summary_readability(summary: str, *, strict: bool = False) -> list[str]:
    """Reject unbroken wall-of-text summaries; enforce scannable multi-paragraph structure."""
    text = str(summary or "").strip()
    if not text:
        return []
    limit = STRICT_SUMMARY_PARAGRAPH_CHARS if strict else MAX_SUMMARY_PARAGRAPH_CHARS
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    errs: list[str] = []
    for idx, para in enumerate(paragraphs, start=1):
        # Normalize single internal line wraps inside a folded paragraph
        flat = re.sub(r"\s+", " ", para)
        if len(flat) > limit:
            errs.append(
                f"[summary] Paragraph {idx} is {len(flat)} characters (max {limit} per paragraph). "
                "Break summary into 2-3 short scannable paragraphs using a YAML literal block (`summary: |`) "
                "with blank lines between paragraphs (1: what breaks & who is exposed; 2: exact code mechanism; "
                "3: upstream release/devel status). See entries/2026/EDB-2026-0001/entry.yaml as the canonical example."
            )
    return errs


def scan_entry_dir(entry_dir: Path, *, strict_prose: bool = False) -> dict[str, Any]:
    entry_schema = json.loads((ROOT / "schema" / "entry.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(entry_schema, format_checker=FormatChecker())

    schema_errors: list[str] = []
    safety_errors: list[str] = []
    duplicate_warnings: list[dict[str, str]] = []

    try:
        yaml_path = resolve_contained_path(entry_dir, "entry.yaml", must_exist=True, field_name="entry.yaml")
    except (ValueError, FileNotFoundError) as exc:
        return {
            "entry_dir": str(entry_dir),
            "passed": False,
            "schema_errors": [f"Missing or unsafe entry.yaml: {exc}"],
            "safety_errors": [],
            "duplicate_warnings": [],
        }

    raw_yaml_text = yaml_path.read_text(encoding="utf-8")
    safety_errors.extend(scan_text_for_prompt_injection(raw_yaml_text, "entry.yaml"))
    entry = yaml.safe_load(raw_yaml_text)
    if isinstance(entry, dict):
        safety_errors.extend(
            scan_structured_value_for_prompt_injection(entry, "entry.yaml", code_keys={"snippet", "apply_command"})
        )
        for idx, ref in enumerate(entry.get("references") or []):
            if isinstance(ref, dict) and ref.get("url"):
                safety_errors.extend(scan_url_for_blocked_host(str(ref["url"]), f"entry.yaml:references[{idx}].url"))
        ms = entry.get("maintainer_status") if isinstance(entry.get("maintainer_status"), dict) else {}
        for ukey in ("upstream_issue_url", "upstream_pr_url", "staging_pr_url"):
            if ms.get(ukey):
                safety_errors.extend(scan_url_for_blocked_host(str(ms[ukey]), f"entry.yaml:maintainer_status.{ukey}"))
    for err in sorted(validator.iter_errors(entry), key=lambda e: list(e.path)):
        loc = ".".join(str(p) for p in err.path) or "<root>"
        schema_errors.append(f"[{loc}] {err.message}")
    if isinstance(entry, dict) and entry.get("summary"):
        schema_errors.extend(validate_summary_readability(str(entry["summary"]), strict=strict_prose))

    # Scan companion version_matrix.yaml, comments.yaml, and patches/*.yaml inside the entry directory if present
    vm_path = entry_dir / "version_matrix.yaml"
    if vm_path.is_file():
        vm_raw = vm_path.read_text(encoding="utf-8")
        safety_errors.extend(scan_text_for_prompt_injection(vm_raw, "version_matrix.yaml"))
        try:
            vm_doc = yaml.safe_load(vm_raw)
            safety_errors.extend(scan_structured_value_for_prompt_injection(vm_doc, "version_matrix.yaml"))
            if isinstance(vm_doc, dict):
                go = vm_doc.get("git_origin")
                if isinstance(go, dict) and go.get("repo_url"):
                    safety_errors.extend(
                        scan_url_for_blocked_host(str(go["repo_url"]), "version_matrix.yaml:git_origin.repo_url")
                    )
        except yaml.YAMLError:
            pass

    comments_path = entry_dir / "comments.yaml"
    if comments_path.is_file():
        c_raw = comments_path.read_text(encoding="utf-8")
        safety_errors.extend(scan_text_for_prompt_injection(c_raw, "comments.yaml"))
        try:
            c_doc = yaml.safe_load(c_raw)
            safety_errors.extend(scan_structured_value_for_prompt_injection(c_doc, "comments.yaml"))
            if isinstance(c_doc, dict):
                for idx, cmt in enumerate(c_doc.get("comments") or []):
                    if isinstance(cmt, dict) and cmt.get("evidence_url"):
                        safety_errors.extend(
                            scan_url_for_blocked_host(str(cmt["evidence_url"]), f"comments.yaml:comments[{idx}].evidence_url")
                        )
        except yaml.YAMLError:
            pass
    patches_dir = entry_dir / "patches"
    if patches_dir.is_dir():
        for p_yaml in sorted(patches_dir.glob("*.yaml")):
            p_raw = p_yaml.read_text(encoding="utf-8")
            p_loc = f"patches/{p_yaml.name}"
            safety_errors.extend(scan_text_for_prompt_injection(p_raw, p_loc))
            try:
                p_doc = yaml.safe_load(p_raw)
                safety_errors.extend(scan_structured_value_for_prompt_injection(p_doc, p_loc, code_keys={"apply_command"}))
                if isinstance(p_doc, dict) and p_doc.get("upstream_pr_url"):
                    safety_errors.extend(scan_url_for_blocked_host(str(p_doc["upstream_pr_url"]), f"{p_loc}:upstream_pr_url"))
            except yaml.YAMLError:
                pass

    raw_repro = entry.get("reproduction") if isinstance(entry, dict) else None
    repro = raw_repro if isinstance(raw_repro, dict) else {}
    lang = str(repro.get("language", "")).strip().lower()
    raw_target = entry.get("target") if isinstance(entry, dict) else None
    target_pkg = str(raw_target.get("package", "")).strip() if isinstance(raw_target, dict) else ""

    for key in ("script_file", "patch_file"):
        fname = repro.get(key)
        if not fname:
            continue
        try:
            fpath = resolve_contained_path(entry_dir, str(fname), field_name=f"reproduction.{key}")
        except ValueError as exc:
            safety_errors.append(str(exc))
            continue
        if not fpath.is_file():
            schema_errors.append(f"Missing reproduction.{key}: {fname}")
            continue
        src = fpath.read_text(encoding="utf-8")
        safety_errors.extend(scan_text_for_prompt_injection(src, str(fname), allow_html_comments=True))
        if lang in ("python", "r", "bash"):
            safety_errors.extend(scan_source_by_lang(src, str(fname), lang))
            if key == "script_file" and target_pkg:
                safety_errors.extend(check_target_package_referenced(src, target_pkg, lang, str(fname)))
        else:
            schema_errors.append(f"Unsupported reproduction.language: {lang!r}")

    env_file = repro.get("env_file")
    if env_file:
        try:
            epath = resolve_contained_path(entry_dir, str(env_file), field_name="reproduction.env_file")
        except ValueError as exc:
            safety_errors.append(str(exc))
        else:
            if not epath.is_file():
                schema_errors.append(f"Missing reproduction.env_file: {env_file}")
            else:
                try:
                    env_doc = yaml.safe_load(epath.read_text(encoding="utf-8"))
                    target_eco = str(raw_target.get("ecosystem", "")).strip().lower() if isinstance(raw_target, dict) else None
                    env_schema_errs, env_safety_errs = validate_env_yaml_safety(
                        env_doc, lang, str(env_file), ecosystem=target_eco
                    )
                    schema_errors.extend(env_schema_errs)
                    safety_errors.extend(env_safety_errs)
                except Exception as exc:
                    schema_errors.append(f"Invalid YAML in {env_file}: {exc}")

    if isinstance(entry, dict) and not schema_errors:
        duplicate_warnings = check_duplicates(entry, ROOT / "dist" / "index.json")

    passed = len(schema_errors) == 0 and len(safety_errors) == 0
    return {
        "entry_id": entry.get("id") if isinstance(entry, dict) else None,
        "entry_dir": str(entry_dir),
        "passed": passed,
        "schema_errors": schema_errors,
        "safety_errors": safety_errors,
        "duplicate_warnings": duplicate_warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic schema + static safety scanner for ErrataDB entries.")
    parser.add_argument("entries", nargs="*", help="Entry directory path(s) to scan.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--repo-records", action="store_true", help="Also scan repo-wide datasets, paper checks, and updates for hidden text / prompt injection.")
    parser.add_argument("--strict-prose", action="store_true", help="Enforce strict <=480-char single-paragraph readability limit on entry.yaml summaries.")
    args = parser.parse_args()
    if not args.entries and not args.repo_records:
        parser.error("provide at least one entry directory or pass --repo-records")

    results = [scan_entry_dir(Path(p), strict_prose=args.strict_prose) for p in args.entries]
    repo_issues = scan_repo_records_for_prompt_injection(ROOT) if args.repo_records else []
    all_ok = all(r["passed"] for r in results) and len(repo_issues) == 0

    if args.json:
        out_payload: dict[str, Any] = {"passed": all_ok, "results": results}
        if args.repo_records:
            out_payload["repo_record_issues"] = repo_issues
        print(json.dumps(out_payload, indent=2))
    else:
        for r in results:
            status = "PASS" if r["passed"] else "FAIL"
            print(f"[{status}] {r.get('entry_id') or r['entry_dir']}")
            for e in r["schema_errors"]:
                print(f"  SCHEMA: {e}")
            for e in r["safety_errors"]:
                print(f"  SAFETY: {e}")
            for w in r["duplicate_warnings"]:
                print(f"  DUP?:   {w['id']} - {w['title']} ({w['reason']})")
        if repo_issues:
            print("[FAIL] repo_records")
            for e in repo_issues:
                print(f"  SAFETY: {e}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
