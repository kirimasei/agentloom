"""Client for ``codex app-server``: newline-delimited JSON-RPC over the child's stdio.

Messages carry no ``"jsonrpc"`` field. Client requests get ``{"id", "result"|"error"}`` replies; the server
pushes notifications (``{"method", "params"}``) and its own requests (``{"id", "method", "params"}``, e.g.
approvals) which must be answered with the same ``id``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from typing import Any, Awaitable, Callable, Optional

from agentloom.procutil import resolve_argv, spawn_kwargs, stop_tree

log = logging.getLogger("agentloom.worker.codex")

NotificationHandler = Callable[[str, dict], Awaitable[None]]
RequestHandler = Callable[[str, dict], Awaitable[Any]]
LINE_LIMIT = 64 * 1024 * 1024  # one message can hold a whole command output or thread snapshot


class AppServerError(RuntimeError):
    pass


class RpcError(AppServerError):
    def __init__(self, method: str, error: dict):
        self.code = (error or {}).get("code")
        self.rpc_message = str((error or {}).get("message") or error)
        super().__init__(f"{method}: {self.rpc_message[:500]}")


class UnsupportedRequest(Exception):
    """Raised by a request handler to answer a server request with JSON-RPC 'method not found'."""


class AppServer:
    def __init__(
        self,
        argv: list[str],
        cwd: str,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
        env: Optional[dict] = None,
        client_version: str = "",
    ):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.on_notification = on_notification
        self.on_request = on_request
        self.client_version = client_version
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.server_info: dict = {}
        self._next_id = 0
        self._pending: dict[int, tuple[str, asyncio.Future]] = {}
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._answering: dict[Any, asyncio.Task] = {}
        self._reader: Optional[asyncio.Task] = None
        self._stderr_tail: list[str] = []

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self, timeout: float = 30.0) -> dict:
        os.makedirs(self.cwd, exist_ok=True)
        self.proc = await asyncio.create_subprocess_exec(
            *resolve_argv(self.argv),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            env=self.env,
            limit=LINE_LIMIT,
            **spawn_kwargs(),
        )
        self._reader = asyncio.create_task(self._read_loop())
        self._spawn(self._drain_stderr())
        try:
            self.server_info = await self.request(
                "initialize",
                {"clientInfo": {"name": "agentloom", "title": "AgentLoom", "version": self.client_version}, "capabilities": None},
                timeout=timeout,
            )
        except Exception:
            await self.close()
            raise
        await self.notify("initialized")
        return self.server_info

    async def request(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = 120.0) -> Any:
        if not self.alive:
            raise AppServerError("codex app-server is not running")
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = (method, fut)
        try:
            await self._send({"id": rid, "method": method, "params": params if params is not None else {}})
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise AppServerError(f"{method}: no answer from codex app-server within {timeout:.0f}s") from exc
        finally:
            self._pending.pop(rid, None)

    def cancel_request(self, request_id: Any) -> bool:
        """Stop answering a server request the server already resolved (e.g. its turn was interrupted)."""
        task = self._answering.get(request_id)
        if task and not task.done():
            task.cancel()
            return True
        return False

    async def notify(self, method: str, params: Optional[dict] = None) -> None:
        msg: dict = {"method": method}
        if params is not None:
            msg["params"] = params
        await self._send(msg)

    async def _send(self, msg: dict) -> None:
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise AppServerError("codex app-server is not running")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise AppServerError("codex app-server closed its input") from exc

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except ValueError:  # a single line above LINE_LIMIT: drop it, keep the stream
                    log.warning("codex app-server sent an oversized message; skipped")
                    continue
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    log.debug(f"codex app-server non-JSON output: {line[:200]!r}")
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                    entry = self._pending.get(msg["id"])
                    if entry and not entry[1].done():
                        method, fut = entry
                        if "error" in msg:
                            fut.set_exception(RpcError(method, msg.get("error") or {}))
                        else:
                            fut.set_result(msg.get("result"))
                elif "id" in msg and "method" in msg:
                    rid = msg["id"]
                    task = self._spawn(self._answer(msg))
                    self._answering[rid] = task
                    task.add_done_callback(lambda _t, r=rid: self._answering.pop(r, None))
                elif "method" in msg:
                    try:
                        await self.on_notification(str(msg["method"]), msg.get("params") or {})
                    except Exception:
                        log.exception(f"codex notification handler failed for {msg.get('method')}")
        finally:
            code = None
            with contextlib.suppress(Exception):
                code = await asyncio.wait_for(self.proc.wait(), timeout=5)
            tail = " | ".join(self._stderr_tail[-5:])
            err = AppServerError(f"codex app-server exited (code {code})" + (f": {tail[:600]}" if tail else ""))
            for _method, fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            with contextlib.suppress(Exception):
                await self.on_notification("agentloom/exited", {"code": code, "stderr": tail})

    async def _answer(self, msg: dict) -> None:
        rid, method = msg.get("id"), str(msg.get("method") or "")
        try:
            result = await self.on_request(method, msg.get("params") or {})
            reply: dict = {"id": rid, "result": result if result is not None else {}}
        except UnsupportedRequest:
            reply = {"id": rid, "error": {"code": -32601, "message": f"{method} is not supported by AgentLoom"}}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception(f"codex server request {method} failed")
            reply = {"id": rid, "error": {"code": -32603, "message": str(exc)[:500]}}
        with contextlib.suppress(AppServerError):
            await self._send(reply)

    async def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr_tail = (self._stderr_tail + [text[-400:]])[-20:]
                log.debug(f"codex: {text[:400]}")

    async def close(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            with contextlib.suppress(Exception):
                if self.proc.stdin:
                    self.proc.stdin.close()
            await stop_tree(self.proc, grace=3.0)
        if self._reader:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._reader, timeout=5)
        for task in list(self._tasks):
            task.cancel()
