"""Cross-platform path comparison helpers (Windows drive letters, backslashes, case-insensitivity)."""

from __future__ import annotations

import os
import sys

IS_WINDOWS = sys.platform.startswith("win")


def match_form(path: str, windows: bool | None = None) -> str:
    """Canonical string form for prefix/glob comparisons: '/' separators; lower-case on Windows."""
    windows = IS_WINDOWS if windows is None else windows
    p = str(path or "")
    if windows:
        return p.replace("\\", "/").lower()
    return p


def is_within(path: str, root: str, windows: bool | None = None) -> bool:
    """True if ``path`` equals or lies below ``root`` (both already absolute/real)."""
    p = match_form(path, windows)
    r = match_form(root, windows).rstrip("/")
    if not r:  # POSIX "/" root
        return p.startswith("/")
    if len(r) == 2 and r[1] == ":":  # bare drive "d:" from "D:\\"
        return p.startswith(r + "/") or p == r
    return p == r or p.startswith(r + "/")


def real(path: str) -> str:
    try:
        return os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    except OSError:
        return os.path.abspath(os.path.expanduser(path))
