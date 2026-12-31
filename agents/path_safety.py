#!/usr/bin/env python3
"""Shared strict path containment and canonical entry discovery helpers for ErrataDB.

Rejects absolute paths, path traversal (`..`), NUL bytes, backslashes, and symlinks in
EVERY path component beneath the trusted root directory.
"""

from __future__ import annotations

import os
from pathlib import Path


def _validate_rel_parts(rel_path: str, *, allow_subdirs: bool = False) -> list[str]:
    if not isinstance(rel_path, str):
        raise ValueError(f"Expected relative path string, got {type(rel_path).__name__}")
    raw = rel_path.strip()
    if not raw:
        raise ValueError("Empty relative path is disallowed")
    if "\x00" in raw or "\\" in raw:
        raise ValueError(f"Unsafe path characters in {rel_path!r}")
    if raw.startswith("/") or os.path.isabs(raw):
        raise ValueError(f"Absolute path disallowed: {rel_path!r}")

    parts = [p for p in raw.split("/") if p != ""]
    if not parts:
        raise ValueError(f"Empty path components in {rel_path!r}")
    if not allow_subdirs and len(parts) != 1:
        raise ValueError(f"Nested path disallowed (single filename required): {rel_path!r}")
    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"Path traversal component disallowed: {rel_path!r}")
    return parts


def resolve_contained_path(
    root: Path,
    rel_path: str,
    *,
    allow_subdirs: bool = False,
    must_exist: bool = False,
    field_name: str = "path",
) -> Path:
    """Resolve `rel_path` strictly inside `root`, rejecting symlinks in every component."""
    try:
        parts = _validate_rel_parts(rel_path, allow_subdirs=allow_subdirs)
    except ValueError as exc:
        raise ValueError(f"Unsafe {field_name}: {exc}") from exc

    if root.is_symlink():
        raise ValueError(f"Root directory for {field_name} must not be a symlink: {root}")
    root_resolved = root.resolve(strict=True)

    cur = root_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected in {field_name}: {cur}")

    resolved = cur.resolve(strict=must_exist)
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path escapes containment root in {field_name}: {rel_path!r}")
    if not allow_subdirs and resolved.parent != root_resolved:
        raise ValueError(f"Path escapes immediate directory in {field_name}: {rel_path!r}")
    return resolved


def assert_no_symlinks_between(root: Path, target: Path, *, field_name: str = "path") -> Path:
    """Ensure `target` lies inside `root` with zero symlink components along the relative path."""
    if root.is_symlink():
        raise ValueError(f"Root directory for {field_name} must not be a symlink: {root}")
    root_resolved = root.resolve(strict=True)
    # Build relative parts without following symlinks first if possible
    try:
        rel = target.relative_to(root)
    except ValueError:
        try:
            rel = target.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"Path outside root in {field_name}: {target}") from exc

    cur = root_resolved
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise ValueError(f"Unsafe path component in {field_name}: {target}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected in {field_name}: {cur}")

    resolved = cur.resolve(strict=cur.exists())
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Resolved path escapes root in {field_name}: {target}")
    return resolved


def discover_entry_dirs(entries_root: Path) -> list[Path]:
    """Canonical recursive discovery of `entries/**/entry.yaml`, rejecting symlinks."""
    if not entries_root.exists():
        return []
    if entries_root.is_symlink():
        raise ValueError(f"entries root must not be a symlink: {entries_root}")
    root_resolved = entries_root.resolve(strict=True)

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        dp = Path(dirpath)
        # Never descend into symlinks or nested patches/ directories
        clean_dirs = []
        for d in sorted(dirnames):
            cand = dp / d
            if cand.is_symlink():
                raise ValueError(f"Symlink directory rejected under entries/: {cand}")
            if d == "patches":
                continue
            clean_dirs.append(d)
        dirnames[:] = clean_dirs

        if "entry.yaml" in filenames:
            ey = dp / "entry.yaml"
            if ey.is_symlink():
                raise ValueError(f"Symlink entry.yaml rejected: {ey}")
            assert_no_symlinks_between(root_resolved, ey, field_name="entry.yaml")
            found.append(dp)

    found.sort()
    return found
