"""Cross-platform helpers for spawning and stopping agent CLI processes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import sys

IS_WINDOWS = sys.platform.startswith("win")


def resolve_argv(argv: list[str]) -> list[str]:
    """Resolve the executable via PATH (PATHEXT on Windows); wrap .cmd/.bat shims with cmd.exe."""
    if not argv:
        return argv
    exe = argv[0]
    found = shutil.which(exe) or exe
    if IS_WINDOWS and found.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", found, *argv[1:]]
    return [found, *argv[1:]]


def spawn_kwargs() -> dict:
    """Run children in their own process group so the whole tree can be stopped."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


async def signal_tree(proc: asyncio.subprocess.Process, hard: bool = False) -> None:
    """SIGTERM (or SIGKILL) the process group; on Windows terminate the whole tree with taskkill."""
    if proc.returncode is not None:
        return
    if IS_WINDOWS:
        args = ["taskkill", "/T", "/PID", str(proc.pid)] + (["/F"] if hard else [])
        with contextlib.suppress(Exception):
            p = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await asyncio.wait_for(p.wait(), timeout=10)
        if hard:
            with contextlib.suppress(Exception):
                proc.kill()
        return
    sig = signal.SIGKILL if hard else signal.SIGTERM
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(Exception):
            proc.send_signal(sig)


async def stop_tree(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    """Terminate politely, then forcefully."""
    for hard in (False, True):
        await signal_tree(proc, hard=hard)
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
            return
        except asyncio.TimeoutError:
            continue
