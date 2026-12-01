"""Cross-platform helpers for spawning and stopping agent CLI processes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys

IS_WINDOWS = sys.platform.startswith("win")


_NPM_SHIM_TARGET = re.compile(r'"%(?:~?dp0%?)\\?([^"%]+?\.(?:js|mjs|cjs))"', re.IGNORECASE)


def unwrap_npm_shim(shim_path: str) -> list[str] | None:
    """For an npm cmd-shim (``claude.cmd``) return ``[node, <script.js>]`` so cmd.exe is bypassed.

    cmd.exe re-parses every argument: a newline (e.g. a multi-line ``--append-system-prompt``)
    truncates the command and ``% ^ & |`` are interpreted. Running node directly avoids that.
    """
    try:
        with open(shim_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(20000)
    except OSError:
        return None
    m = _NPM_SHIM_TARGET.search(text)
    if not m:
        return None
    base = os.path.dirname(os.path.abspath(shim_path))
    script = os.path.normpath(os.path.join(base, m.group(1).replace("\\", os.sep)))
    if not os.path.isfile(script):
        return None
    local_node = os.path.join(base, "node.exe")
    node = local_node if os.path.isfile(local_node) else (shutil.which("node") or "")
    if not node:
        return None
    return [node, script]


def resolve_argv(argv: list[str], windows: bool | None = None) -> list[str]:
    """Resolve the executable via PATH (PATHEXT on Windows).

    Windows ``.cmd``/``.bat`` shims: npm shims are unwrapped to ``node script.js``; anything else
    is wrapped with ``cmd.exe /d /s /c`` (arguments containing newlines are unsafe there).
    """
    if not argv:
        return argv
    windows = IS_WINDOWS if windows is None else windows
    exe = argv[0]
    found = shutil.which(exe) or exe
    if windows and found.lower().endswith((".cmd", ".bat")):
        direct = unwrap_npm_shim(found)
        if direct:
            return [*direct, *argv[1:]]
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


# ── command templates (one-shot CLI adapter) ────────────────────────────
WINDOWS_ARG_SAFE_LIMIT = 24000  # CreateProcess caps the whole command line at 32767 chars


def split_command(command: str, windows: bool | None = None) -> list[str]:
    """Split a command template into argv; on Windows keep backslashes (``C:\\Tools\\x.exe``)."""
    import shlex

    windows = IS_WINDOWS if windows is None else windows
    text = (command or "").strip()
    if not text:
        return []
    if not windows:
        return shlex.split(text)
    lexer = shlex.shlex(text, posix=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    out: list[str] = []
    for tok in lexer:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tok = tok[1:-1]
        out.append(tok)
    return out


def is_batch_file(path: str) -> bool:
    return (path or "").lower().endswith((".cmd", ".bat"))


def render_cli_argv(
    template: list[str],
    prompt: str,
    thread_id: str = "",
    prompt_via: str = "auto",
    stdin_template: list[str] | None = None,
    windows: bool | None = None,
) -> tuple[list[str], str | None]:
    """Render ``{prompt}``/``{thread_id}``; returns (argv, stdin_text).

    The prompt goes to stdin instead of argv when the template has no ``{prompt}``, when
    ``prompt_via == "stdin"``, or (auto) on Windows when the executable is a ``.cmd``/``.bat`` shim
    (cmd.exe re-parses arguments: newlines truncate and ``% ^ & |`` get interpreted) or the prompt
    would exceed the command-line limit.
    """
    windows = IS_WINDOWS if windows is None else windows
    has_placeholder = any("{prompt}" in tok for tok in template)
    use_stdin = not has_placeholder
    if has_placeholder:
        mode = (prompt_via or "auto").lower()
        if mode == "stdin":
            use_stdin = True
        elif mode == "auto" and windows:
            exe = shutil.which(template[0]) or template[0]
            use_stdin = is_batch_file(exe) or len(prompt) > WINDOWS_ARG_SAFE_LIMIT
    if use_stdin:
        base = list(stdin_template) if (stdin_template and has_placeholder) else [t for t in template if t != "{prompt}"]
        argv = [t.replace("{prompt}", "").replace("{thread_id}", thread_id) for t in base]
        return argv, prompt
    return [t.replace("{prompt}", prompt).replace("{thread_id}", thread_id) for t in template], None
