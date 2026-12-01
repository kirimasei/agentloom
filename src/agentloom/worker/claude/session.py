"""Long-lived Claude Code CLI session driven over the stream-json control protocol.

One :class:`ClaudeSession` owns one ``claude -p --input-format stream-json`` process
(the same protocol the official Agent SDK speaks).  It supports:

* multi-turn conversations in one process (``send`` → :class:`TurnResult`)
* streaming events (text / thinking deltas, tool calls, tool results, usage)
* host-answered permission prompts (``can_use_tool`` → ``permission_handler``)
* PreToolUse hook callbacks (``hook_callback`` → ``hook_handler``)
* ``interrupt``, live ``set_model`` / ``set_permission_mode``
* turns the CLI starts on its own (e.g. a background task finished)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("agentloom.worker.claude")

EventSink = Callable[[dict], Awaitable[None]]
RequestHandler = Callable[[dict], Awaitable[dict]]

STREAM_LIMIT = 64 * 1024 * 1024
TOOL_OUTPUT_PREVIEW = 6000
TOOL_INPUT_PREVIEW = 20000
HOOK_CALLBACK_ID = "agentloom_pre_tool_use"


class ClaudeSessionError(RuntimeError):
    """Raised when the CLI process cannot be started or dies unexpectedly."""


class ResumeFailedError(ClaudeSessionError):
    """Raised when ``--resume <id>`` points at a conversation the CLI cannot find."""


@dataclass
class SessionSpec:
    """Everything needed to (re)start one CLI process."""

    claude_bin: str = "claude"
    cwd: str = ""
    model: str = ""
    effort: str = ""
    permission_mode: str = "manual"
    resume_session_id: str = ""
    new_session_id: str = ""
    add_dirs: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    append_system_prompt: str = ""
    mcp_config: str = ""
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    def build_argv(self) -> list[str]:
        argv = [
            self.claude_bin,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-prompt-tool",
            "stdio",
        ]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            argv += ["--effort", self.effort]
        if self.permission_mode:
            argv += ["--permission-mode", self.permission_mode]
        if self.resume_session_id:
            argv += ["--resume", self.resume_session_id]
        elif self.new_session_id:
            argv += ["--session-id", self.new_session_id]
        if self.append_system_prompt:
            argv += ["--append-system-prompt", self.append_system_prompt]
        if self.mcp_config:
            argv += ["--mcp-config", self.mcp_config]
        argv += list(self.extra_args)
        # Variadic options go last so they can never swallow another argument.
        if self.add_dirs:
            argv += ["--add-dir", *self.add_dirs]
        if self.allowed_tools:
            argv += ["--allowedTools", *self.allowed_tools]
        if self.disallowed_tools:
            argv += ["--disallowedTools", *self.disallowed_tools]
        return argv


@dataclass
class TurnResult:
    text: str
    ok: bool
    interrupted: bool = False
    error: str = ""
    session_id: str = ""
    unsolicited: bool = False
    meta: dict = field(default_factory=dict)
    timeline: list[dict] = field(default_factory=list)


def _truncate(text: Any, limit: int) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n…[已截断，共 {len(s)} 字符]"


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict):
                if blk.get("type") == "text":
                    parts.append(str(blk.get("text") or ""))
                elif blk.get("type") == "image":
                    parts.append("[图片]")
                else:
                    parts.append(json.dumps(blk, ensure_ascii=False)[:500])
            else:
                parts.append(str(blk))
        return "\n".join(parts)
    return "" if content is None else json.dumps(content, ensure_ascii=False, default=str)


class _Turn:
    """Collects events for one user message → result exchange."""

    def __init__(self, sink: Optional[EventSink], unsolicited: bool = False):
        self.sink = sink
        self.unsolicited = unsolicited
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.started = time.time()
        self.last_activity = time.monotonic()
        self.timeline: list[dict] = []
        self.texts: list[str] = []
        self.cur_text: Optional[list[str]] = None
        self.tools: dict[str, dict] = {}
        self.interrupted = False
        self.saw_output = False

    async def emit(self, event: dict) -> None:
        self.last_activity = time.monotonic()
        if self.sink is None:
            return
        try:
            await self.sink(event)
        except Exception as exc:  # never let a UI sink break the protocol loop
            log.debug(f"event sink error: {exc}")

    def streamed_text(self) -> str:
        parts = list(self.texts)
        if self.cur_text:
            parts.append("".join(self.cur_text))
        return "\n\n".join(p for p in parts if p.strip())


class ClaudeSession:
    """Owns one long-lived Claude Code CLI process."""

    def __init__(
        self,
        spec: SessionSpec,
        permission_handler: Optional[RequestHandler] = None,
        hook_handler: Optional[RequestHandler] = None,
        session_sink: Optional[EventSink] = None,
        unsolicited_handler: Optional[Callable[[TurnResult], Awaitable[None]]] = None,
        name: str = "",
    ):
        self.spec = spec
        self.permission_handler = permission_handler
        self.hook_handler = hook_handler
        self.session_sink = session_sink
        self.unsolicited_handler = unsolicited_handler
        self.name = name or "claude"

        self.proc: Optional[asyncio.subprocess.Process] = None
        self.session_id = spec.resume_session_id or spec.new_session_id or ""
        self.model = spec.model
        self.permission_mode = spec.permission_mode
        self.cwd = spec.cwd
        self.tools: list[str] = []
        self.background_tasks: list[dict] = []
        self.last_used = time.monotonic()
        self.started_at = 0.0

        self._turn: Optional[_Turn] = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._handler_tasks: dict[str, asyncio.Task] = {}
        self._reader: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._stderr: deque[str] = deque(maxlen=60)
        self._closing = False
        self._req_seq = 0
        self._exit_waiter: Optional[asyncio.Task] = None

    # ── lifecycle ─────────────────────────────────────────────────────
    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self._closing

    @property
    def busy(self) -> bool:
        return self._turn is not None

    def stderr_tail(self, lines: int = 12) -> str:
        return "\n".join(list(self._stderr)[-lines:])

    async def start(self, init_timeout: float = 120.0) -> None:
        argv = self.spec.build_argv()
        cwd = os.path.expanduser(self.spec.cwd or "~")
        os.makedirs(cwd, exist_ok=True)
        env = os.environ.copy()
        env.update(self.spec.env or {})
        log.info(f"[{self.name}] starting claude (cwd={cwd}, model={self.spec.model or 'default'}, "
                 f"effort={self.spec.effort or 'default'}, mode={self.spec.permission_mode}, "
                 f"resume={self.spec.resume_session_id or '-'})")
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise ClaudeSessionError(f"找不到 Claude Code 可执行文件：{self.spec.claude_bin}") from exc
        self.started_at = time.time()
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        try:
            await self.request(
                {
                    "subtype": "initialize",
                    "hooks": {
                        "PreToolUse": [
                            {"matcher": None, "hookCallbackIds": [HOOK_CALLBACK_ID], "timeout": 86400}
                        ]
                    }
                    if self.hook_handler
                    else None,
                },
                timeout=init_timeout,
            )
        except Exception as exc:
            if self._stderr_task:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(self._stderr_task), timeout=2)
            tail = self.stderr_tail()
            await self.close(grace=1.0)
            if "no conversation found" in tail.lower():
                raise ResumeFailedError(tail or str(exc)) from exc
            raise ClaudeSessionError(f"Claude Code 启动失败：{tail or exc}") from exc

    async def close(self, grace: float = 8.0) -> None:
        """Close stdin, wait for a clean exit, then escalate to signals on the process group."""
        if self.proc is None:
            return
        self._closing = True
        proc = self.proc
        if proc.stdin and not proc.stdin.is_closing():
            with contextlib.suppress(Exception):
                proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
        except asyncio.TimeoutError:
            await self._signal_group(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                await self._signal_group(signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=5)
        for task in list(self._handler_tasks.values()):
            task.cancel()
        if self._reader:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._reader, timeout=3)
        self._fail_pending("Claude Code 进程已退出")

    async def kill(self) -> None:
        self._closing = True
        await self._signal_group(signal.SIGKILL)
        if self.proc:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.proc.wait(), timeout=5)
        self._fail_pending("Claude Code 进程已被终止")

    async def _signal_group(self, sig: int) -> None:
        if not self.proc or self.proc.returncode is not None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(Exception):
                self.proc.send_signal(sig)

    def _fail_pending(self, reason: str) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ClaudeSessionError(reason))
        self._pending.clear()
        turn = self._turn
        if turn and not turn.future.done():
            text = turn.streamed_text()
            tail = self.stderr_tail(6)
            turn.future.set_result(
                TurnResult(
                    text=text,
                    ok=False,
                    interrupted=turn.interrupted,
                    error=reason + (f"\n{tail}" if tail and not turn.interrupted else ""),
                    session_id=self.session_id,
                    unsolicited=turn.unsolicited,
                    timeline=turn.timeline,
                    meta={"duration_ms": int((time.time() - turn.started) * 1000)},
                )
            )
        self._turn = None
        self._idle.set()

    # ── low-level I/O ─────────────────────────────────────────────────
    async def _write(self, obj: dict) -> None:
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            raise ClaudeSessionError("Claude Code 进程不可写")
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()

    async def request(self, request: dict, timeout: float = 30.0) -> dict:
        """Send a host → CLI control request and await its control_response."""
        self._req_seq += 1
        req_id = f"al_{self._req_seq}_{uuid.uuid4().hex[:8]}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._write({"type": "control_request", "request_id": req_id, "request": request})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def _stderr_loop(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            try:
                line = await self.proc.stderr.readline()
            except Exception:
                break
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self._stderr.append(text[:2000])
                log.debug(f"[{self.name}] stderr: {text[:300]}")

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except (asyncio.LimitOverrunError, ValueError) as exc:
                    log.warning(f"[{self.name}] oversized stdout line skipped: {exc}")
                    with contextlib.suppress(Exception):
                        await self.proc.stdout.read(STREAM_LIMIT)
                    continue
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    log.debug(f"[{self.name}] non-JSON stdout: {line[:200]!r}")
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    await self._dispatch(ev)
                except Exception as exc:
                    log.warning(f"[{self.name}] dispatch error for {ev.get('type')}: {exc}")
        finally:
            if self.proc:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.proc.wait(), timeout=10)
            code = self.proc.returncode if self.proc else None
            if not self._closing:
                log.warning(f"[{self.name}] claude exited unexpectedly (code={code}): {self.stderr_tail(4)}")
            self._fail_pending(f"Claude Code 进程已退出（code={code}）")

    # ── event dispatch ────────────────────────────────────────────────
    def _current_turn(self) -> _Turn:
        if self._turn is None:
            # The CLI started a turn on its own (e.g. a background task finished).
            self._turn = _Turn(self.session_sink, unsolicited=True)
            self._idle.clear()
        return self._turn

    async def _emit_session(self, event: dict) -> None:
        if self.session_sink:
            with contextlib.suppress(Exception):
                await self.session_sink(event)

    async def _dispatch(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "control_response":
            resp = ev.get("response") or {}
            fut = self._pending.get(resp.get("request_id") or "")
            if fut and not fut.done():
                if resp.get("subtype") == "error":
                    fut.set_exception(ClaudeSessionError(str(resp.get("error") or "control request failed")))
                else:
                    fut.set_result(resp.get("response") or {})
            return
        if t == "control_request":
            req_id = ev.get("request_id") or ""
            task = asyncio.create_task(self._answer_control(req_id, ev.get("request") or {}))
            self._handler_tasks[req_id] = task
            task.add_done_callback(lambda _t, rid=req_id: self._handler_tasks.pop(rid, None))
            return
        if t == "control_cancel_request":
            task = self._handler_tasks.get(ev.get("request_id") or "")
            if task:
                task.cancel()
            return
        if t == "system":
            await self._on_system(ev)
            return
        if t == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            await self._emit_session({"kind": "usage", "rate_limit": info})
            return
        if t == "stream_event":
            await self._on_stream_event(ev)
            return
        if t == "assistant":
            await self._on_assistant(ev)
            return
        if t == "user":
            await self._on_user(ev)
            return
        if t == "result":
            await self._on_result(ev)
            return

    async def _on_system(self, ev: dict) -> None:
        sub = ev.get("subtype")
        if sub == "init":
            self.session_id = ev.get("session_id") or self.session_id
            self.model = ev.get("model") or self.model
            self.permission_mode = ev.get("permissionMode") or self.permission_mode
            self.cwd = ev.get("cwd") or self.cwd
            self.tools = list(ev.get("tools") or [])
            event = {
                "kind": "session",
                "session_id": self.session_id,
                "model": self.model,
                "permission_mode": self.permission_mode,
                "cwd": self.cwd,
            }
            if self._turn:
                await self._turn.emit(event)
            else:
                await self._emit_session(event)
            return
        if sub == "status" and ev.get("permissionMode"):
            self.permission_mode = ev.get("permissionMode")
            return
        if sub in ("background_tasks_changed", "background_tasks"):
            self.background_tasks = list(ev.get("tasks") or [])
            await self._emit_session({"kind": "background_tasks", "tasks": self.background_tasks})
            return
        notices = {
            "compact_boundary": "上下文已自动压缩",
            "api_retry": "API 请求重试中…",
            "model_fallback": "模型已回退",
            "task_started": "后台任务已启动",
            "task_notification": "后台任务有新进展",
        }
        if sub in notices:
            detail = ev.get("description") or ev.get("message") or ev.get("summary") or ""
            event = {"kind": "notice", "subtype": sub, "text": notices[sub] + (f"：{detail}" if detail else "")}
            if self._turn:
                await self._turn.emit(event)
            else:
                await self._emit_session(event)

    async def _on_stream_event(self, ev: dict) -> None:
        if ev.get("parent_tool_use_id"):
            return  # sub-agent token stream: summarised through its tool events instead
        se = ev.get("event") or {}
        st = se.get("type")
        turn = self._current_turn()
        if st == "content_block_start":
            blk = se.get("content_block") or {}
            btype = blk.get("type")
            if btype == "text":
                turn.cur_text = []
            elif btype == "thinking":
                await turn.emit({"kind": "thinking_start"})
            elif btype in ("tool_use", "server_tool_use", "mcp_tool_use"):
                tid = blk.get("id") or ""
                if tid and tid not in turn.tools:
                    turn.tools[tid] = {"id": tid, "name": blk.get("name") or "", "status": "pending"}
                    await turn.emit({"kind": "tool_pending", "id": tid, "name": blk.get("name") or ""})
        elif st == "content_block_delta":
            d = se.get("delta") or {}
            dt = d.get("type")
            if dt == "text_delta":
                txt = d.get("text") or ""
                if txt:
                    if turn.cur_text is None:
                        turn.cur_text = []
                    turn.cur_text.append(txt)
                    turn.saw_output = True
                    await turn.emit({"kind": "text", "delta": txt})
            elif dt == "thinking_delta":
                txt = d.get("thinking") or ""
                if txt:
                    await turn.emit({"kind": "thinking", "delta": txt})
        elif st == "content_block_stop":
            if turn.cur_text is not None:
                text = "".join(turn.cur_text)
                if text.strip():
                    turn.texts.append(text)
                    turn.timeline.append({"type": "text", "text": text})
                turn.cur_text = None

    async def _on_assistant(self, ev: dict) -> None:
        msg = ev.get("message") or {}
        parent = ev.get("parent_tool_use_id")
        turn = self._current_turn()
        for blk in msg.get("content") or []:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use"):
                tid = blk.get("id") or ""
                info = turn.tools.get(tid) or {"id": tid}
                info.update(
                    {
                        "name": blk.get("name") or info.get("name") or "",
                        "input": blk.get("input") or {},
                        "status": "running",
                        "parent": parent,
                        "started": time.time(),
                    }
                )
                turn.tools[tid] = info
                turn.timeline.append(
                    {
                        "type": "tool",
                        "id": tid,
                        "name": info["name"],
                        "input": _truncate(info["input"], 2000),
                        "parent": parent,
                    }
                )
                raw_input = info["input"]
                encoded = json.dumps(raw_input, ensure_ascii=False, default=str)
                preview_input = (
                    raw_input if len(encoded) <= TOOL_INPUT_PREVIEW else {"_truncated": _truncate(encoded, TOOL_INPUT_PREVIEW)}
                )
                await turn.emit(
                    {
                        "kind": "tool_start",
                        "id": tid,
                        "name": info["name"],
                        "input": preview_input,
                        "parent": parent,
                    }
                )
            elif blk.get("type") == "text" and not parent and not turn.saw_output:
                # No partial deltas were seen (e.g. partial messages disabled): use the full block.
                text = str(blk.get("text") or "")
                if text.strip():
                    turn.texts.append(text)
                    turn.timeline.append({"type": "text", "text": text})
                    await turn.emit({"kind": "text", "delta": text})

    async def _on_user(self, ev: dict) -> None:
        msg = ev.get("message") or {}
        content = msg.get("content")
        turn = self._current_turn()
        if isinstance(content, str):
            if "[Request interrupted by user" in content:
                turn.interrupted = True
            return
        for blk in content or []:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and "[Request interrupted by user" in str(blk.get("text") or ""):
                turn.interrupted = True
            if blk.get("type") != "tool_result":
                continue
            tid = blk.get("tool_use_id") or ""
            info = turn.tools.get(tid) or {"id": tid, "name": ""}
            is_error = bool(blk.get("is_error"))
            output = _tool_result_text(blk.get("content"))
            info["status"] = "error" if is_error else "done"
            info["ended"] = time.time()
            turn.tools[tid] = info
            for item in reversed(turn.timeline):
                if item.get("type") == "tool" and item.get("id") == tid:
                    item["ok"] = not is_error
                    item["output"] = _truncate(output, 1500)
                    break
            await turn.emit(
                {
                    "kind": "tool_end",
                    "id": tid,
                    "name": info.get("name") or "",
                    "is_error": is_error,
                    "output": _truncate(output, TOOL_OUTPUT_PREVIEW),
                    "parent": ev.get("parent_tool_use_id"),
                }
            )

    async def _on_result(self, ev: dict) -> None:
        turn = self._turn or _Turn(None, unsolicited=True)
        if turn.cur_text:
            text = "".join(turn.cur_text)
            if text.strip():
                turn.texts.append(text)
                turn.timeline.append({"type": "text", "text": text})
            turn.cur_text = None
        self.session_id = ev.get("session_id") or self.session_id
        subtype = ev.get("subtype") or ""
        result_text = ev.get("result")
        terminal = ev.get("terminal_reason") or ""
        interrupted = turn.interrupted or terminal.startswith("aborted")
        text = result_text if isinstance(result_text, str) and result_text.strip() else turn.streamed_text()
        is_error = bool(ev.get("is_error")) and not interrupted
        model_usage = ev.get("modelUsage") or {}
        meta = {
            "session_id": self.session_id,
            "model": next(iter(model_usage.keys()), self.model) if model_usage else self.model,
            "duration_ms": ev.get("duration_ms") or int((time.time() - turn.started) * 1000),
            "duration_api_ms": ev.get("duration_api_ms"),
            "num_turns": ev.get("num_turns"),
            "cost_usd": ev.get("total_cost_usd"),
            "usage": ev.get("usage") or {},
            "terminal_reason": terminal,
            "stop_reason": ev.get("stop_reason"),
            "permission_denials": [
                {"tool": d.get("tool_name"), "input": _truncate(d.get("tool_input"), 300)}
                for d in (ev.get("permission_denials") or [])[:20]
                if isinstance(d, dict)
            ],
            "tools_used": len([1 for t in turn.tools.values() if t.get("status") in ("done", "error")]),
        }
        errors = ev.get("errors")
        error_text = ""
        if is_error:
            if isinstance(errors, list) and errors:
                error_text = "; ".join(str(e) for e in errors)[:1000]
            else:
                error_text = subtype or "error"
        result = TurnResult(
            text=text or "",
            ok=not is_error,
            interrupted=interrupted,
            error=error_text,
            session_id=self.session_id,
            unsolicited=turn.unsolicited,
            meta=meta,
            timeline=turn.timeline[-200:],
        )
        await turn.emit({"kind": "result", "ok": result.ok, "interrupted": interrupted, "meta": meta})
        self._turn = None
        self._idle.set()
        if not turn.future.done():
            turn.future.set_result(result)
        if turn.unsolicited and self.unsolicited_handler and (result.text.strip() or result.error):
            asyncio.create_task(self.unsolicited_handler(result))

    async def _answer_control(self, req_id: str, req: dict) -> None:
        subtype = req.get("subtype")
        try:
            if subtype == "can_use_tool":
                if self.permission_handler is None:
                    response = {"behavior": "deny", "message": "No permission handler configured"}
                else:
                    response = await self.permission_handler(req)
            elif subtype == "hook_callback":
                if self.hook_handler is None:
                    response = {}
                else:
                    response = await self.hook_handler(req)
            else:
                await self._write(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "error",
                            "request_id": req_id,
                            "error": f"AgentLoom host does not support '{subtype}'",
                        },
                    }
                )
                return
            await self._write(
                {
                    "type": "control_response",
                    "response": {"subtype": "success", "request_id": req_id, "response": response},
                }
            )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning(f"[{self.name}] control handler '{subtype}' failed: {exc}")
            with contextlib.suppress(Exception):
                fallback = (
                    {"behavior": "deny", "message": f"AgentLoom 审批通道异常：{exc}"}
                    if subtype == "can_use_tool"
                    else {}
                )
                await self._write(
                    {
                        "type": "control_response",
                        "response": {"subtype": "success", "request_id": req_id, "response": fallback},
                    }
                )

    # ── public API ────────────────────────────────────────────────────
    async def send(
        self,
        content: Any,
        sink: Optional[EventSink] = None,
        idle_timeout: float = 0,
        max_duration: float = 0,
    ) -> TurnResult:
        """Send one user message and wait for its result.

        ``content`` is a string or a list of Anthropic content blocks (text/image).
        ``idle_timeout``: interrupt when no event arrives for this many seconds (0 = off).
        ``max_duration``: interrupt after this many seconds in total (0 = off).
        """
        if not self.alive:
            raise ClaudeSessionError("Claude Code 进程未运行")
        await self._idle.wait()
        turn = _Turn(sink)
        self._turn = turn
        self._idle.clear()
        self.last_used = time.monotonic()
        try:
            await self._write(
                {
                    "type": "user",
                    "session_id": self.session_id or "",
                    "parent_tool_use_id": None,
                    "message": {"role": "user", "content": content},
                }
            )
        except Exception as exc:
            self._turn = None
            self._idle.set()
            raise ClaudeSessionError(f"发送消息失败：{exc}") from exc

        watchdog = None
        if idle_timeout > 0 or max_duration > 0:
            watchdog = asyncio.create_task(self._watchdog(turn, idle_timeout, max_duration))
        try:
            return await turn.future
        finally:
            if watchdog:
                watchdog.cancel()
            self.last_used = time.monotonic()

    async def _watchdog(self, turn: _Turn, idle_timeout: float, max_duration: float) -> None:
        started = time.monotonic()
        while not turn.future.done():
            await asyncio.sleep(2)
            now = time.monotonic()
            idle = now - turn.last_activity
            # Waiting for a human decision is not "idle".
            waiting_human = bool(self._handler_tasks)
            reason = ""
            if idle_timeout > 0 and idle > idle_timeout and not waiting_human:
                reason = f"超过 {int(idle_timeout)} 秒没有任何输出"
            elif max_duration > 0 and now - started > max_duration:
                reason = f"运行超过总时长上限 {int(max_duration)} 秒"
            if reason:
                log.warning(f"[{self.name}] watchdog: {reason}; interrupting")
                await turn.emit({"kind": "notice", "subtype": "timeout", "text": reason + "，已自动中断"})
                await self.interrupt()
                return

    async def interrupt(self, hard_after: float = 15.0) -> None:
        """Interrupt the running turn; kill the process if it does not stop in time."""
        turn = self._turn
        if turn is None:
            return
        turn.interrupted = True
        try:
            await self.request({"subtype": "interrupt"}, timeout=10)
        except Exception as exc:
            log.warning(f"[{self.name}] interrupt request failed: {exc}")
        try:
            await asyncio.wait_for(asyncio.shield(turn.future), timeout=hard_after)
        except asyncio.TimeoutError:
            log.warning(f"[{self.name}] turn did not stop after interrupt; killing process")
            await self.kill()
        except Exception:
            pass

    async def set_model(self, model: str) -> None:
        if not model or model == self.spec.model:
            return
        await self.request({"subtype": "set_model", "model": model}, timeout=30)
        self.spec.model = model
        self.model = model

    async def set_permission_mode(self, mode: str) -> None:
        if not mode or mode == self.spec.permission_mode:
            return
        await self.request({"subtype": "set_permission_mode", "mode": mode}, timeout=30)
        self.spec.permission_mode = mode
        self.permission_mode = mode

    async def wait_idle(self) -> None:
        await self._idle.wait()


__all__ = [
    "ClaudeSession",
    "ClaudeSessionError",
    "ResumeFailedError",
    "SessionSpec",
    "TurnResult",
]
