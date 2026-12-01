"""Process-level helpers for long-running workers: logging and single-instance PID files."""

from __future__ import annotations

import atexit
import logging
import logging.handlers
import os
import sys
from typing import Optional

IS_WINDOWS = sys.platform == "win32"


def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> None:
    """Configure root logging; tolerate ``pythonw`` (sys.stderr is None) and use UTF-8 files."""
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    if sys.stderr is not None:
        try:
            if hasattr(sys.stderr, "reconfigure"):
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    if log_file:
        path = os.path.abspath(os.path.expanduser(log_file))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


def pid_alive(pid: int) -> bool:
    """Cross-platform liveness check. Never uses os.kill(pid, 0) on Windows (that terminates!)."""
    if pid <= 0:
        return False
    if IS_WINDOWS:  # pragma: no cover - windows only
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # access denied => exists
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_pid_file(path: str) -> None:
    """Write our PID; exit with code 3 if another live instance already holds the file."""
    path = os.path.abspath(os.path.expanduser(path))
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                other = int((f.read() or "0").strip() or 0)
        except (OSError, ValueError):
            other = 0
        if other and other != os.getpid() and pid_alive(other):
            print(f"[agentloom] Another worker is already running (pid {other}, {path}).", file=sys.stderr)
            sys.exit(3)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    def _cleanup() -> None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(path)
        except OSError:
            pass

    atexit.register(_cleanup)
