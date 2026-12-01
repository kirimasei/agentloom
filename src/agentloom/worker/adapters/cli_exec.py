"""Generic one-shot CLI coding-agent adapter (Codex, OpenCode, custom; legacy Claude preset).

For Claude Code prefer ``--adapter claude`` (long-lived sessions, approvals, interrupt).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import signal
import time
from typing import Optional

from agentloom.worker.adapters import BaseAdapter, StreamCallback

log = logging.getLogger("agentloom.worker.cli")

CLI_PRESETS: dict[str, list[str]] = {
    "claude": ["claude", "-p"],
    "codex": ["codex", "exec", "{prompt}"],
    "opencode": ["opencode", "run", "{prompt}"],
}


class CLIExecAdapter(BaseAdapter):
    def __init__(
        self,
        command: Optional[str] = None,
        preset: str = "claude",
        timeout: int = 3600,
        idle_timeout: int = 0,
    ):
        self.timeout = max(0, int(timeout or 0))
        self.idle_timeout = max(0, int(idle_timeout or 0))
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        if command and command.strip():
            self.argv_template = shlex.split(command.strip())
            self.adapter_name = f"cli:{self.argv_template[0]}"
        else:
            preset_key = (preset or "claude").strip().lower()
            if preset_key not in CLI_PRESETS:
                raise ValueError(f"Unknown CLI preset '{preset}' and no --cli-command provided")
            self.argv_template = list(CLI_PRESETS[preset_key])
            self.adapter_name = f"cli:{preset_key}"

    def capabilities(self) -> dict:
        return {"features": ["stream_text", "interrupt"]}

    async def cancel(self, thread_id: str) -> bool:
        proc = self._procs.get(thread_id)
        if not proc:
            return False
        await _kill_group(proc)
        return True

    async def invoke(
        self,
        prompt: str,
        thread_id: str,
        sender: str,
        raw_msg: dict,
        on_chunk: Optional[StreamCallback] = None,
    ) -> Optional[str]:
        has_placeholder = any("{prompt}" in tok for tok in self.argv_template)
        argv = [tok.replace("{prompt}", prompt).replace("{thread_id}", thread_id) for tok in self.argv_template]
        stdin_bytes = None if has_placeholder else prompt.encode("utf-8")
        chunks: list[str] = []
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._procs[thread_id] = proc
            if proc.stdin and stdin_bytes is not None:
                proc.stdin.write(stdin_bytes)
                await proc.stdin.drain()
                proc.stdin.close()

            assert proc.stdout is not None and proc.stderr is not None
            stderr_task = asyncio.create_task(proc.stderr.read())
            started = time.monotonic()
            last_output = started
            timed_out = ""
            while True:
                wait = 5.0
                try:
                    buf = await asyncio.wait_for(proc.stdout.read(4096), timeout=wait)
                except asyncio.TimeoutError:
                    buf = None
                now = time.monotonic()
                if buf:
                    last_output = now
                    text_part = buf.decode("utf-8", errors="replace")
                    chunks.append(text_part)
                    if on_chunk:
                        await on_chunk(text_part)
                elif buf == b"":
                    break
                if self.idle_timeout and now - last_output > self.idle_timeout:
                    timed_out = f"超过 {self.idle_timeout} 秒没有输出"
                elif self.timeout and now - started > self.timeout:
                    timed_out = f"超过总时长上限 {self.timeout} 秒"
                if timed_out:
                    log.warning(f"CLI '{argv[0]}' {timed_out}; killing process group")
                    await _kill_group(proc)
                    break
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=10)
            err_txt = ""
            with contextlib.suppress(Exception):
                err_txt = (await asyncio.wait_for(stderr_task, timeout=5)).decode("utf-8", errors="replace").strip()
            out = "".join(chunks).strip()
            if timed_out:
                return (out + "\n\n" if out else "") + f"[已中止：{timed_out}，以上为已产生的输出]"
            if proc.returncode not in (0, None):
                if proc.returncode < 0 and out:
                    return out + "\n\n[已中断]"
                log.warning(f"CLI '{argv[0]}' exited {proc.returncode}: {err_txt[:300]}")
                return out or f"[CLI exited {proc.returncode}] {err_txt[:2000]}"
            return out or "(empty output)"
        except asyncio.CancelledError:
            if proc:
                await _kill_group(proc)
            raise
        except Exception as exc:
            log.error(f"CLI execution error: {exc}")
            out = "".join(chunks).strip()
            return (out + "\n\n" if out else "") + f"[CLI 执行错误] {exc}"
        finally:
            self._procs.pop(thread_id, None)


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(Exception):
                proc.send_signal(sig)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
            return
        except asyncio.TimeoutError:
            continue
