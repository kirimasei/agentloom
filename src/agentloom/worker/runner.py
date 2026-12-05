"""Outbound WebSocket WorkerRunner for AgentLoom.

Protocol v4 additions over v3:
* structured ``run_event`` stream (text / thinking deltas, tool cards, notices)
* tool approvals with allow once / always allow / deny, ``approval_cancel``
* ``run_cancel`` (interrupt), ``settings_update``, ``session_reset``
* replies carry ``meta`` (model, usage, cost, duration, tool timeline)
* no reply truncation: oversized replies are uploaded as an artifact
* ``[[MEMORY: scope | title]] … [[/MEMORY]]`` blocks are saved to the hub memory store
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import signal
import sys
import tempfile
import time
from typing import Optional

import httpx
import websockets

from agentloom import __version__, pathutil
from agentloom.protocol import (
    APPROVAL_DIRECTIVE_PATTERN,
    ARTIFACT_ID_PATTERN,
    ARTIFACT_UPLOAD_PATTERN,
    extract_approval_directives,
    extract_artifact_upload_directives,
    extract_memory_directives,
    extract_memory_forget_directives,
    extract_mentions,
    format_memories,
    format_pending_approvals,
    replace_memory_directives,
    replace_memory_forget_directives,
    sanitize_artifact_filename,
    to_http_url,
    to_ws_url,
)
from agentloom.transfer import TransferError, download_artifact_async, upload_file_async
from agentloom.worker.adapters import BaseAdapter, RunContext, RunResult
from agentloom.worker.fs import MAX_READ, FSError, WorkspaceFS

log = logging.getLogger("agentloom.worker")

PROTOCOL_VERSION = 4
DELTA_FLUSH_CHARS = 96
DELTA_FLUSH_SECONDS = 0.08
HISTORY_CHAR_BUDGET = 24000
META_MAX_BYTES = 200_000


class _RunEmitter:
    """Batches text/thinking deltas and forwards structured run events to the hub."""

    def __init__(self, runner: "WorkerRunner", run_id: str, thread_id: str, stream_id: str):
        self.runner = runner
        self.run_id = run_id
        self.thread_id = thread_id
        self.stream_id = stream_id
        self.seq = 0
        self.legacy_seq = 0
        self.kind: Optional[str] = None
        self.buf: list[str] = []
        self.buf_len = 0
        self.last_flush = time.monotonic()
        self.text_parts: list[str] = []
        self._ticker = asyncio.create_task(self._tick())

    async def _tick(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.15)
                if self.buf and time.monotonic() - self.last_flush >= DELTA_FLUSH_SECONDS:
                    await self.flush()
        except asyncio.CancelledError:
            pass

    async def emit(self, event: dict) -> None:
        kind = event.get("kind")
        if kind in ("text", "thinking"):
            delta = str(event.get("delta") or "")
            if not delta:
                return
            if kind == "text":
                self.text_parts.append(delta)
            if self.kind not in (None, kind):
                await self.flush()
            self.kind = kind
            self.buf.append(delta)
            self.buf_len += len(delta)
            if self.buf_len >= DELTA_FLUSH_CHARS or time.monotonic() - self.last_flush >= DELTA_FLUSH_SECONDS:
                await self.flush()
            return
        await self.flush()
        await self._send(event)

    async def flush(self) -> None:
        if not self.buf:
            return
        delta = "".join(self.buf)
        kind = self.kind
        self.buf = []
        self.buf_len = 0
        self.kind = None
        self.last_flush = time.monotonic()
        await self._send({"kind": kind, "delta": delta})
        if kind == "text":
            self.legacy_seq += 1
            await self.runner.send_json(
                {
                    "type": "stream_chunk",
                    "stream_id": self.stream_id,
                    "thread_id": self.thread_id,
                    "delta": delta,
                    "seq": self.legacy_seq,
                }
            )

    async def _send(self, event: dict) -> None:
        self.seq += 1
        await self.runner.send_json(
            {
                "type": "run_event",
                "run_id": self.run_id,
                "thread_id": self.thread_id,
                "stream_id": self.stream_id,
                "seq": self.seq,
                "event": event,
            }
        )

    async def close(self) -> None:
        self._ticker.cancel()
        await self.flush()

    def streamed_text(self) -> str:
        return "".join(self.text_parts)


class WorkerRunner:
    """Maintains an outbound WebSocket connection to an AgentLoom Hub."""

    def __init__(
        self,
        name: str,
        server_url: str,
        token: str,
        adapter: BaseAdapter,
        region: str = "",
        color: str = "",
        mono: str = "",
        capabilities: Optional[list[str]] = None,
        approval_patterns: Optional[list[str]] = None,
        approval_timeout: int = 1800,
        timeout: int = 0,
        max_concurrent: int = 2,
        dry_run: bool = False,
        verbose: bool = False,
        max_artifact_mb: int = 2048,
        artifact_inbox_dir: Optional[str] = None,
        artifact_outbox_dir: Optional[str] = None,
        auto_download_artifacts: bool = True,
        auto_download_recent: int = 10,
        max_inline_reply: int = 200_000,
        upload_roots: Optional[list[str]] = None,
    ):
        self.name = name.strip()
        self.server_url = to_ws_url(server_url)
        self.http_base_url = to_http_url(self.server_url)
        self.token = token.strip()
        self.adapter = adapter
        self.region = region.strip()
        self.color = color.strip()
        self.mono = mono.strip()[:2].upper()
        self.capabilities = [c.strip() for c in (capabilities or []) if c.strip()]
        self.approval_patterns = [p.strip() for p in (approval_patterns or []) if p and p.strip()]
        self.approval_timeout = max(0, int(approval_timeout or 0))
        self.timeout = max(0, int(timeout or 0))
        self.dry_run = dry_run
        self.max_artifact_mb = max(1, int(max_artifact_mb))
        self.artifact_inbox_dir = (
            os.path.abspath(os.path.expanduser(artifact_inbox_dir))
            if artifact_inbox_dir
            else os.path.join(tempfile.gettempdir(), "agentloom-inbox")
        )
        self.auto_download_artifacts = auto_download_artifacts
        self.auto_download_recent = max(0, int(auto_download_recent))
        self.max_inline_reply = max(8000, int(max_inline_reply))
        # Authorized directories for [[ARTIFACT_UPLOAD]] (empty = unrestricted; secrets are always refused).
        self.upload_roots = [pathutil.real(r) for r in (upload_roots or []) if r and r.strip()]
        # Scratch dir the model may write generated files to (always uploadable).
        self.outbox_dir = (
            os.path.abspath(os.path.expanduser(artifact_outbox_dir))
            if artifact_outbox_dir
            else os.path.join(tempfile.gettempdir(), "agentloom-outbox")
        )
        if self.upload_roots:
            os.makedirs(self.outbox_dir, exist_ok=True)
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        if verbose:
            logging.getLogger("agentloom").setLevel(logging.DEBUG)

        self.ws = None
        self.connected = False
        self._running = True
        self._was_replaced = False
        self._restart_requested = False
        self.semaphore = asyncio.Semaphore(max(1, int(max_concurrent)))
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._active: dict[str, asyncio.Task] = {}
        self._cancel_requested: set[str] = set()
        self._pending_approvals: dict[str, asyncio.Future] = {}
        self._memory_acks: dict[str, asyncio.Future] = {}
        self._pending_approval_frames: dict[str, dict] = {}
        self._approval_ids: dict[str, str] = {}
        self._last_usage_sent = 0.0
        self._last_usage: Optional[dict] = None
        self.fs = WorkspaceFS(getattr(self.adapter, "policy", None))

        # Wire the adapter back to us (sessions, approvals, usage, unsolicited output).
        if hasattr(self.adapter, "node_name"):
            self.adapter.node_name = self.name
        if hasattr(self.adapter, "approver"):
            self.adapter.approver = self.request_approval
        if hasattr(self.adapter, "usage_handler"):
            self.adapter.usage_handler = self._on_usage
        self.adapter.set_unsolicited_handler(self._on_unsolicited)

    def stop(self) -> None:
        """Request shutdown; safe from signal handlers (closes the socket so recv() returns at once)."""
        self._running = False
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._close_ws_soon)

    def _close_ws_soon(self) -> None:
        if self.ws is not None:
            asyncio.ensure_future(self._safe_close_ws())

    async def _safe_close_ws(self) -> None:
        with contextlib.suppress(Exception):
            if self.ws is not None:
                await self.ws.close()

    def _upload_denied(self, raw_path: str) -> Optional[str]:
        if not self.upload_roots:
            return None
        target = pathutil.real(raw_path)
        allowed = self.upload_roots + [pathutil.real(self.artifact_inbox_dir), pathutil.real(self.outbox_dir)]
        if any(pathutil.is_within(target, root) for root in allowed):
            return None
        return "outside authorized directories (" + "; ".join(self.upload_roots) + ")"

    def _build_meta(self) -> dict:
        meta = self.adapter.build_meta()
        meta["version"] = __version__
        meta["protocol"] = PROTOCOL_VERSION
        meta["artifact_bridge"] = True
        meta["platform"] = sys.platform
        if self.upload_roots:
            meta.setdefault("file_roots", list(self.upload_roots))
        meta["adapter_caps"] = self.adapter.capabilities()
        if self.region:
            meta["region"] = self.region
        if self.color:
            meta["color"] = self.color
        if self.mono:
            meta["mono"] = self.mono
        if self.capabilities:
            meta["capabilities"] = self.capabilities
        if self.approval_patterns:
            meta["approval_gated"] = True
        return meta

    def _match_approval_pattern(self, content: str) -> Optional[str]:
        text = content or ""
        for pat in self.approval_patterns:
            try:
                if re.search(pat, text, re.IGNORECASE):
                    return pat
            except re.error:
                if pat.lower() in text.lower():
                    return pat
        return None

    # ── connection ────────────────────────────────────────────────────
    async def connect(self, register_signals: bool = True) -> None:
        self._loop = asyncio.get_running_loop()
        if register_signals:
            sigs = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break / console window closed
                sigs.append(signal.SIGBREAK)
            for sig in sigs:
                try:
                    signal.signal(sig, lambda _s, _f: self.stop())
                except (ValueError, OSError):
                    pass

        backoff = 1
        try:
            while self._running:
                heartbeat_task = None
                self._was_replaced = False
                try:
                    log.info(f"Connecting to {self.server_url} as '{self.name}' ({self.adapter.adapter_name})...")
                    async with websockets.connect(
                        self.server_url,
                        ping_interval=30,
                        ping_timeout=30,
                        max_size=64 * 1024 * 1024,
                    ) as ws:
                        self.ws = ws
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "register",
                                    "agent_name": self.name,
                                    "role": "agent",
                                    "token": self.token,
                                    "meta": self._build_meta(),
                                },
                                ensure_ascii=False,
                            )
                        )
                        resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                        if resp.get("type") != "registered":
                            log.error(f"Registration failed: {resp}")
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2, 30)
                            continue
                        log.info(f"Registered as: {resp.get('agent')}")
                        self.connected = True
                        backoff = 1
                        if self._last_usage:
                            await self.send_json({"type": "agent_usage", "usage": self._last_usage})
                        # Approvals still waiting from before a reconnect / hub restart: ask again.
                        for frame in list(self._pending_approval_frames.values()):
                            await self.send_json(frame)
                        heartbeat_task = asyncio.create_task(self.heartbeat_loop())
                        await self.message_loop()
                except websockets.exceptions.ConnectionClosed as exc:
                    log.warning(f"Connection closed: {exc}")
                except Exception as exc:
                    log.error(f"Connection error: {exc}")
                finally:
                    if heartbeat_task:
                        heartbeat_task.cancel()
                    self.connected = False
                    self.ws = None

                if not self._running:
                    break
                if self._was_replaced:
                    log.warning("Replaced by another connection; waiting 15s before retry...")
                    await asyncio.sleep(15)
                else:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)
        finally:
            await self.adapter.close()

    async def send_json(self, payload: dict) -> bool:
        if self.ws and self.connected:
            try:
                await self.ws.send(json.dumps(payload, ensure_ascii=False, default=str))
                return True
            except Exception:
                return False
        return False

    async def _wait_connected(self, seconds: float = 30.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.ws and self.connected:
                return True
            await asyncio.sleep(0.5)
        return bool(self.ws and self.connected)

    async def send_status(self, state: str, thread_id: str = "", detail: str = "", run_id: str = "") -> None:
        await self.send_json({"type": "status", "state": state, "thread_id": thread_id, "detail": detail, "run_id": run_id})

    async def heartbeat_loop(self) -> None:
        while self._running and self.ws and self.connected:
            try:
                await self.send_json({"type": "heartbeat"})
                await asyncio.sleep(25)
            except Exception:
                break

    async def trigger_graceful_restart(self, reason: str) -> None:
        log.info(f"Graceful restart triggered ({reason}); stopping worker loop...")
        self._restart_requested = True
        self._running = False
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass

    async def handle_control(self, msg: dict) -> None:
        action = (msg.get("action") or "").strip()
        log.info(f"Received control command: {action}")
        if action == "restart":
            await self.send_json({"type": "control_ack", "action": "restart", "ok": True, "detail": "restarting"})
            await self.trigger_graceful_restart("control:restart")

    async def message_loop(self) -> None:
        while self._running and self.ws:
            try:
                data = await asyncio.wait_for(self.ws.recv(), timeout=300)
                msg = json.loads(data)
                msg_type = msg.get("type")

                if msg_type == "message_for_you":
                    asyncio.create_task(self.process_message(msg))
                elif msg_type == "approval_registered":
                    req_id = msg.get("request_id") or ""
                    apr_id = msg.get("approval_id") or ""
                    if req_id and apr_id:
                        self._approval_ids[req_id] = apr_id
                elif msg_type == "approval_decision":
                    fut = self._pending_approvals.get(msg.get("request_id") or "")
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg_type == "aux_task":
                    asyncio.create_task(self._handle_aux(msg))
                elif msg_type == "memory_ack":
                    fut = self._memory_acks.get(msg.get("request_id") or "")
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg_type == "approval_decide_result":
                    if not msg.get("ok"):
                        log.warning(f"Approval decision for {msg.get('approval_id')} rejected: {msg.get('error')}")
                elif msg_type == "run_cancel":
                    asyncio.create_task(self.cancel_thread(msg.get("thread_id") or ""))
                elif msg_type == "settings_update":
                    asyncio.create_task(self._apply_settings(msg))
                elif msg_type == "session_reset":
                    asyncio.create_task(self._reset_session(msg))
                elif msg_type == "fs_request":
                    asyncio.create_task(self._handle_fs(msg))
                elif msg_type == "control":
                    asyncio.create_task(self.handle_control(msg))
                elif msg_type == "replaced":
                    self._was_replaced = True
                    break
                elif msg_type == "error":
                    log.error(f"Server error: {msg.get('error')}")
            except asyncio.TimeoutError:
                continue
            except websockets.exceptions.ConnectionClosed:
                break
            except Exception as exc:
                log.error(f"Message loop error: {exc}")
                await asyncio.sleep(1)

    # ── controls ──────────────────────────────────────────────────────
    async def cancel_thread(self, thread_id: str) -> None:
        if not thread_id:
            return
        task = self._active.get(thread_id)
        if task is None:
            return
        self._cancel_requested.add(thread_id)
        try:
            handled = await self.adapter.cancel(thread_id)
        except Exception as exc:
            log.warning(f"adapter cancel failed: {exc}")
            handled = False
        if not handled and not task.done():
            task.cancel()

    async def _apply_settings(self, msg: dict) -> None:
        try:
            await self.adapter.apply_settings(msg.get("thread_id") or "", msg.get("settings") or {})
        except Exception as exc:
            log.warning(f"apply_settings failed: {exc}")

    async def _reset_session(self, msg: dict) -> None:
        tid = msg.get("thread_id") or ""
        try:
            await self.adapter.reset_session(tid)
            ok, detail = True, "session reset"
        except Exception as exc:
            ok, detail = False, str(exc)
        await self.send_json({"type": "control_ack", "action": "session_reset", "thread_id": tid, "ok": ok, "detail": detail})

    async def _handle_fs(self, msg: dict) -> None:
        """Serve the web file panel: list / read / write / export inside the thread's workspace."""
        req_id = msg.get("request_id") or ""
        op = msg.get("op") or ""
        tid = msg.get("thread_id") or ""
        path = msg.get("path") or ""
        try:
            roots = self.adapter.workspace_roots(tid, msg.get("settings") or {})
            if op == "list":
                result = await asyncio.to_thread(self.fs.list, roots, path)
            elif op == "read":
                result = await asyncio.to_thread(self.fs.read, roots, path, int(msg.get("max_bytes") or 0) or MAX_READ)
            elif op == "write":
                result = await asyncio.to_thread(
                    self.fs.write, roots, path, str(msg.get("content") or ""), msg.get("expected_mtime")
                )
            elif op == "export":
                real, root = self.fs.resolve(roots, path)
                self.fs._check(real, root, write=False)
                if not os.path.isfile(real):
                    raise FSError("只能导出文件")
                async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0)) as client:
                    art = await upload_file_async(
                        client, self.http_base_url, self.token, real, thread_id=tid or None,
                        max_bytes=self.max_artifact_mb * 1024 * 1024,
                    )
                result = {"artifact": art}
            else:
                raise FSError(f"不支持的操作：{op}")
            await self.send_json({"type": "fs_response", "request_id": req_id, "ok": True, "result": result})
        except (FSError, TransferError, OSError) as exc:
            await self.send_json({"type": "fs_response", "request_id": req_id, "ok": False, "error": str(exc)})
        except Exception as exc:
            log.exception("fs request failed")
            await self.send_json({"type": "fs_response", "request_id": req_id, "ok": False, "error": f"内部错误：{exc}"})

    async def _on_usage(self, event: dict) -> None:
        info = event.get("rate_limit") or {}
        if not info:
            return
        self._last_usage = info
        now = time.monotonic()
        if now - self._last_usage_sent < 20:
            return
        self._last_usage_sent = now
        await self.send_json({"type": "agent_usage", "usage": info})

    # ── approvals ─────────────────────────────────────────────────────
    async def request_approval(self, thread_id: str, payload: dict) -> dict:
        """Ask the humans on the hub; returns {decision: allow_once|allow_always|deny, note, updated_input}."""
        req_id = f"req_{secrets.token_hex(5)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_approvals[req_id] = fut
        kind = payload.get("kind") or "action"
        action = f"tool:{payload.get('tool_name')}" if kind == "tool" else (payload.get("action") or "action")
        frame = {
            "type": "approval_request",
            "request_id": req_id,
            "thread_id": thread_id,
            "run_id": payload.get("run_id") or "",
            "action": action,
            "summary": payload.get("summary") or action,
            "payload": payload,
            "options": payload.get("options") or ["allow_once", "deny"],
        }
        self._pending_approval_frames[req_id] = frame
        try:
            if not await self.send_json(frame) and not await self._wait_connected(30):
                return {"decision": "deny", "note": "Worker 与 Hub 断开，无法发起审批"}
            timeout = self.approval_timeout or None
            msg = await asyncio.wait_for(fut, timeout=timeout)
            decision = (msg.get("decision") or "").strip()
            decision = {"approved": "allow_once", "rejected": "deny"}.get(decision, decision) or "deny"
            return {
                "decision": decision,
                "note": msg.get("note") or "",
                "updated_input": msg.get("updated_input"),
                "decided_by": msg.get("decided_by") or "",
                "approval_id": msg.get("approval_id") or self._approval_ids.get(req_id, ""),
            }
        except asyncio.TimeoutError:
            await self.send_json({"type": "approval_cancel", "request_id": req_id, "reason": "timeout"})
            return {"decision": "deny", "note": f"审批超时（{self.approval_timeout} 秒内无人处理）"}
        except asyncio.CancelledError:
            await self.send_json({"type": "approval_cancel", "request_id": req_id, "reason": "cancelled"})
            raise
        finally:
            self._pending_approvals.pop(req_id, None)
            self._pending_approval_frames.pop(req_id, None)
            self._approval_ids.pop(req_id, None)

    # ── artifacts ─────────────────────────────────────────────────────
    async def _prepare_incoming_artifacts(self, msg: dict, emit=None) -> list[dict]:
        """Download artifacts referenced in the message plus recent ones from other participants."""
        if not self.auto_download_artifacts or not self.token or not self.http_base_url:
            return []
        thread_id = (msg.get("thread_id") or "").strip() or "default"
        content = msg.get("content") or ""
        candidates: list[str] = []
        seen: set[str] = set()
        for aid in ARTIFACT_ID_PATTERN.findall(content):
            if aid not in seen:
                seen.add(aid)
                candidates.append(aid)
        known = {a.get("id"): a for a in (msg.get("thread_artifacts") or []) if a.get("id")}
        if self.auto_download_recent:
            remote = [a for a in (msg.get("thread_artifacts") or []) if a.get("uploader") != self.name]
            remote.sort(key=lambda a: a.get("created_at") or "")
            for art in remote[-self.auto_download_recent :]:
                aid = (art.get("id") or "").strip()
                if aid and aid not in seen:
                    seen.add(aid)
                    candidates.append(aid)
        if not candidates:
            return []
        inbox = os.path.join(self.artifact_inbox_dir, sanitize_artifact_filename(thread_id))
        results: list[dict] = []
        max_bytes = self.max_artifact_mb * 1024 * 1024
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0)) as client:
            for aid in candidates:
                try:
                    info = await download_artifact_async(
                        client, self.http_base_url, self.token, aid, dest_dir=inbox, max_bytes=max_bytes, meta=known.get(aid)
                        if known.get(aid, {}).get("sha256")
                        else None,
                    )
                    results.append(
                        {
                            "id": aid,
                            "filename": info.get("filename"),
                            "size": int(info.get("size_bytes") or 0),
                            "local_path": info["local_path"],
                        }
                    )
                    if emit and not info.get("cached"):
                        await emit({"kind": "notice", "subtype": "download", "text": f"已下载附件 {info.get('filename')}"})
                except (TransferError, httpx.HTTPError, OSError, KeyError) as exc:
                    log.warning(f"Failed preparing artifact {aid}: {exc}")
        return results

    async def _process_upload_directives(self, reply: str, thread_id: str) -> tuple[str, list[str]]:
        """Upload files/directories referenced via [[ARTIFACT_UPLOAD: ...]] and replace them with receipts."""
        directives = extract_artifact_upload_directives(reply)
        if not directives:
            return reply, []
        outcomes: dict[tuple[str, Optional[str]], str] = {}
        receipts: list[str] = []
        max_bytes = self.max_artifact_mb * 1024 * 1024
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0)) as client:
            for raw_path, custom_name in directives:
                denied = self._upload_denied(raw_path)
                if denied:
                    line = f"⚠️ [Artifact blocked/failed] {raw_path}: {denied}"
                    outcomes[(raw_path, custom_name)] = line
                    receipts.append(line)
                    continue
                try:
                    art = await upload_file_async(
                        client,
                        self.http_base_url,
                        self.token,
                        raw_path,
                        filename=custom_name,
                        thread_id=thread_id or None,
                        max_bytes=max_bytes,
                    )
                    line = (
                        f"📎 [Artifact uploaded] {art.get('filename')} ({art.get('size_bytes', 0)} B, "
                        f"id: {art.get('id')}, sha256: {(art.get('sha256') or '')[:12]})"
                    )
                    if art.get("note"):
                        line += f" — {art['note']}"
                except (TransferError, httpx.HTTPError, OSError) as exc:
                    line = f"⚠️ [Artifact blocked/failed] {raw_path}: {exc}"
                outcomes[(raw_path, custom_name)] = line
                receipts.append(line)

        def _replace(m: re.Match) -> str:
            inner = m.group(1)
            if "|" in inner:
                rp, _, rn = inner.partition("|")
                key = (rp.strip().strip('"').strip("'"), rn.strip().strip('"').strip("'") or None)
            else:
                key = (inner.strip().strip('"').strip("'"), None)
            return outcomes.get(key, m.group(0))

        parts = re.split(r"(```[\s\S]*?```)", reply)
        for idx in range(0, len(parts), 2):
            parts[idx] = ARTIFACT_UPLOAD_PATTERN.sub(_replace, parts[idx])
        return "".join(parts), receipts

    async def _handle_aux(self, msg: dict) -> None:
        """One-shot helper jobs requested by the hub (thread titles, summaries)."""
        req_id = msg.get("request_id") or ""
        fn = getattr(self.adapter, "aux", None)
        if fn is None:
            await self.send_json({"type": "aux_result", "request_id": req_id, "ok": False, "error": "not supported"})
            return
        try:
            text = await fn(str(msg.get("task") or ""), str(msg.get("text") or ""))
            await self.send_json({"type": "aux_result", "request_id": req_id, "ok": bool(text), "text": text or ""})
        except Exception as exc:
            log.warning(f"aux task {msg.get('task')} failed: {exc}")
            await self.send_json({"type": "aux_result", "request_id": req_id, "ok": False, "error": str(exc)[:300]})

    async def _process_approval_directives(self, reply: str, thread_id: str) -> str:
        """Forward [[APPROVE|REJECT: apr_id | why]] lines to the hub (it enforces the human grant rules)."""
        items = extract_approval_directives(reply)
        if not items:
            return reply
        receipts: dict[str, str] = {}
        for decision, aid, note in items:
            sent = await self.send_json(
                {"type": "approval_decide", "approval_id": aid, "decision": decision, "note": note, "thread_id": thread_id}
            )
            label = "批准" if decision == "approved" else "拒绝"
            receipts[aid] = (
                f"🗳️ [审批决定已提交] #{aid} {label}" + (f"：{note}" if note else "")
                if sent
                else f"⚠️ [审批决定未送达] #{aid}（连接断开）"
            )

        def _replace(m: re.Match) -> str:
            return receipts.get(m.group(2), m.group(0))

        parts = re.split(r"(```[\s\S]*?```)", reply)
        for idx in range(0, len(parts), 2):
            parts[idx] = APPROVAL_DIRECTIVE_PATTERN.sub(_replace, parts[idx])
        return "".join(parts)

    async def _process_memory_directives(self, reply: str, thread_id: str) -> str:
        """Save [[MEMORY]] blocks and archive [[MEMORY_FORGET]] directives once the hub acknowledges them."""
        items = extract_memory_directives(reply)
        if items:
            receipts: list[str] = []
            loop = asyncio.get_running_loop()
            for item in items:
                req_id = f"mem_{secrets.token_hex(5)}"
                fut: asyncio.Future = loop.create_future()
                self._memory_acks[req_id] = fut
                ack: Optional[dict] = None
                try:
                    sent = await self.send_json({"type": "memory_save", "thread_id": thread_id, "request_id": req_id, **item})
                    if sent:
                        with contextlib.suppress(asyncio.TimeoutError):
                            ack = await asyncio.wait_for(fut, timeout=10)
                finally:
                    self._memory_acks.pop(req_id, None)
                if ack and ack.get("ok"):
                    action = ack.get("action") or ("updated" if ack.get("updated") else "inserted")
                    verb = {"updated": "已更新", "merged": "已合并到相似记忆"}.get(action, "已记住")
                    ref = f"（#{ack.get('memory_id')}）" if action == "merged" and ack.get("memory_id") else ""
                    receipts.append(f"🧠 {verb}（{item['scope']}）：{item['title']}{ref}")
                else:
                    why = (ack or {}).get("error") or ("Hub 未确认" if sent else "连接已断开")
                    receipts.append(f"⚠️ 记忆未保存（{item['scope']}）：{item['title']} — {why}")
            reply = replace_memory_directives(reply, receipts)

        forgets = extract_memory_forget_directives(reply)
        if forgets:
            f_receipts: list[str] = []
            loop = asyncio.get_running_loop()
            for item in forgets:
                req_id = f"mem_{secrets.token_hex(5)}"
                fut = loop.create_future()
                self._memory_acks[req_id] = fut
                ack = None
                try:
                    sent = await self.send_json(
                        {
                            "type": "memory_forget",
                            "thread_id": thread_id,
                            "request_id": req_id,
                            "memory_id": item["memory_id"],
                            "reason": item.get("reason") or "",
                        }
                    )
                    if sent:
                        with contextlib.suppress(asyncio.TimeoutError):
                            ack = await asyncio.wait_for(fut, timeout=10)
                finally:
                    self._memory_acks.pop(req_id, None)
                if ack and ack.get("ok"):
                    title = ack.get("title") or item["memory_id"]
                    f_receipts.append(f"🧹 已归档过期记忆：{title}（#{item['memory_id']}）")
                else:
                    why = (ack or {}).get("error") or ("Hub 未确认" if sent else "连接已断开")
                    f_receipts.append(f"⚠️ 记忆未归档（#{item['memory_id']}）— {why}")
            reply = replace_memory_forget_directives(reply, f_receipts)
        return reply

    async def _upload_text(self, text: str, filename: str, thread_id: str) -> Optional[dict]:
        fd, path = tempfile.mkstemp(prefix="agentloom-reply-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0)) as client:
                return await upload_file_async(
                    client, self.http_base_url, self.token, path, filename=filename, thread_id=thread_id or None
                )
        except Exception as exc:
            log.warning(f"Uploading oversized reply failed: {exc}")
            return None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    # ── prompts ───────────────────────────────────────────────────────
    def build_prompt(self, msg: dict, downloaded_artifacts: Optional[list[dict]] = None) -> str:
        """Full prompt for stateless adapters (history + memories + files + rules)."""
        sender = msg.get("sender", "user")
        content = msg.get("content", "")
        thread_id = msg.get("thread_id", "")
        thread_info = msg.get("thread_info") or {}
        recent = msg.get("recent_messages") or []

        lines: list[str] = []
        budget = HISTORY_CHAR_BUDGET
        for m in reversed(recent[:-1]):
            line = f"[{m.get('sender')}]: {str(m.get('content', ''))[:4000]}"
            if budget - len(line) < 0:
                break
            budget -= len(line)
            lines.append(line)
        history_block = "\n".join(reversed(lines)) if lines else "(no prior messages)"

        memory_block = format_memories(msg.get("memories") or [])
        if memory_block:
            memory_block = "\n" + memory_block + "\n"

        approvals_block = format_pending_approvals(msg.get("pending_approvals") or [])
        if approvals_block:
            approvals_block = "\n" + approvals_block + "\n"

        artifacts_block = ""
        if downloaded_artifacts:
            artifacts_block = "\n[Downloaded Thread Artifacts]\n" + "\n".join(
                f"- {a['id']} ({a['filename']}, {a['size']} B) -> {a['local_path']}" for a in downloaded_artifacts
            ) + "\n"

        return (
            f"You are remote worker node '{self.name}' ({self.adapter.adapter_name}) on AgentLoom.\n"
            f"Thread: {thread_id} (participants: {', '.join(thread_info.get('participants', []))})\n\n"
            f"[Recent History]\n{history_block}\n"
            f"{memory_block}"
            f"\n[Current Message from {sender}]\n{content}\n"
            f"{artifacts_block}"
            f"{approvals_block}\n"
            f"[Rules]\n"
            f"1. Execute requested checks/tasks directly and report verified results.\n"
            f"2. Only @mention another node when handoff is required; never @mention yourself (@{self.name}).\n"
            f"3. To send files or directories back, write them to disk and put `[[ARTIFACT_UPLOAD: /path]]` "
            f"(or `[[ARTIFACT_UPLOAD: /path | name.ext]]`) on its own line; never upload token/secret files."
            + (
                f" Uploads are only allowed from: {'; '.join(self.upload_roots)}; write generated files to {self.outbox_dir}.\n"
                if self.upload_roots
                else "\n"
            )
            + f"4. Shared memory (BE STRICT — default is NOT to save): only save when explicitly asked or for durable cross-session rules/preferences; never save one-off troubleshooting/status updates. Reuse existing title or `| supersedes=<mem_id>` to update; use `[[MEMORY_FORGET: <mem_id>]]` to archive outdated memories:\n"
            f"`[[MEMORY: global|project:<name>|agent:{self.name} | title]]`\\ncontent\\n`[[/MEMORY]]`."
        )

    # ── message processing ────────────────────────────────────────────
    async def process_message(self, msg: dict) -> None:
        thread_id = msg.get("thread_id") or ""
        lock = self._thread_locks.setdefault(thread_id, asyncio.Lock())
        if lock.locked():
            await self.send_status("queued", thread_id, "排队中：同一线程的上一条消息仍在执行")
        async with lock:
            async with self.semaphore:
                self._active[thread_id] = asyncio.current_task()
                self._cancel_requested.discard(thread_id)
                try:
                    await self._run_one(msg)
                finally:
                    self._active.pop(thread_id, None)
                    self._cancel_requested.discard(thread_id)

    async def _run_one(self, msg: dict) -> None:
        thread_id = msg.get("thread_id", "")
        sender = msg.get("sender", "user")
        content = msg.get("content", "")
        run_id = msg.get("run_id") or f"run_{secrets.token_hex(5)}"
        stream_id = f"str_{secrets.token_hex(4)}"
        emitter = _RunEmitter(self, run_id, thread_id, stream_id)
        await self.send_status("working", thread_id, "Running...", run_id)
        result: Optional[RunResult] = None
        try:
            matched = self._match_approval_pattern(content)
            if matched:
                await self.send_status("working", thread_id, f"等待审批（{matched}）", run_id)
                decision = await self.request_approval(
                    thread_id,
                    {
                        "kind": "pattern",
                        "action": f"pattern:{matched}",
                        "summary": f"来自 {sender} 的任务命中审批规则 '{matched}'：{content[:240]}",
                        "options": ["allow_once", "deny"],
                        "run_id": run_id,
                    },
                )
                if decision.get("decision") not in ("allow_once", "allow_always"):
                    note = decision.get("note") or ""
                    result = RunResult(
                        text=f"[审批未通过] 命中规则 `{matched}` 的任务未执行" + (f"：{note}" if note else "。"),
                        ok=True,
                    )
            if result is None:
                attachments = await self._prepare_incoming_artifacts(msg, emit=emitter.emit)
                ctx = RunContext(
                    run_id=run_id,
                    thread_id=thread_id,
                    sender=sender,
                    content=content,
                    prompt="" if self.adapter.keeps_session else self.build_prompt(msg, attachments),
                    raw_msg=msg,
                    settings=msg.get("settings") or {},
                    attachments=attachments,
                    memories=msg.get("memories") or [],
                    emit=emitter.emit,
                    request_approval=lambda payload: self.request_approval(thread_id, {**payload, "run_id": run_id}),
                )
                if self.dry_run:
                    result = RunResult(text=f"[DRY RUN @ {self.name}] received message from {sender}")
                elif self.timeout:
                    result = await asyncio.wait_for(self.adapter.run(ctx), timeout=self.timeout)
                else:
                    result = await self.adapter.run(ctx)
        except asyncio.CancelledError:
            if thread_id not in self._cancel_requested:
                await emitter.close()
                raise
            result = RunResult(text=emitter.streamed_text(), ok=False, interrupted=True)
        except asyncio.TimeoutError:
            result = RunResult(text=emitter.streamed_text(), ok=False, error=f"超过总时长上限 {self.timeout} 秒")
        except Exception as exc:
            log.exception("process_message error")
            result = RunResult(text=emitter.streamed_text(), ok=False, error=str(exc))
        finally:
            await emitter.close()
        await self._deliver_result(thread_id, run_id, stream_id, result)

    async def _on_unsolicited(self, thread_id: str, result: RunResult) -> None:
        """Output the backend produced on its own (e.g. a background task finished)."""
        run_id = f"run_{secrets.token_hex(5)}"
        await self._deliver_result(thread_id, run_id, f"str_{secrets.token_hex(4)}", result)

    async def _deliver_result(self, thread_id: str, run_id: str, stream_id: str, result: RunResult) -> None:
        reply = result.text or ""
        if result.interrupted:
            reply = (reply.rstrip() + "\n\n" if reply.strip() else "") + "[已中断]"
        elif not result.ok:
            err = result.error or "unknown error"
            reply = (reply.rstrip() + "\n\n" if reply.strip() else "") + f"[Error] {self.name}: {err}"
        receipts: list[str] = []
        try:
            reply, receipts = await self._process_upload_directives(reply, thread_id)
            reply = await self._process_memory_directives(reply, thread_id)
            reply = await self._process_approval_directives(reply, thread_id)
        except Exception as exc:
            log.warning(f"post-processing failed: {exc}")
        reply = re.sub(r"\n{3,}", "\n\n", reply.strip()) or "(无输出)"
        if len(reply) > self.max_inline_reply:
            art = await self._upload_text(reply, f"reply-{run_id}.md", thread_id)
            head = reply[:20000]
            if art:
                reply = (
                    f"{head}\n\n…[回复共 {len(reply)} 字符，完整内容已作为附件上传："
                    f"{art.get('filename')}（id: {art.get('id')}）]"
                )
            else:
                reply = reply[: self.max_inline_reply] + "\n\n…[回复过长，已截断]"

        meta = dict(result.meta or {})
        meta.update({"run_id": run_id, "ok": result.ok, "interrupted": result.interrupted})
        if result.error:
            meta["error"] = result.error[:2000]
        if receipts:
            meta["receipts"] = receipts
        meta = _shrink_meta(meta)
        mentions = extract_mentions(reply, exclude=self.name)

        await self._wait_connected(30)
        sent = await self.send_json(
            {
                "type": "reply",
                "thread_id": thread_id,
                "stream_id": stream_id,
                "run_id": run_id,
                "content": reply,
                "mentions": mentions,
                "meta": meta,
            }
        )
        if not sent:
            log.error("Cannot send reply: WebSocket disconnected past grace window")
        state = "idle" if (result.ok or result.interrupted) and sent else "error"
        await self.send_status(state, thread_id, "", run_id)


def _shrink_meta(meta: dict) -> dict:
    """Keep reply metadata (tool timeline) under a size budget."""
    try:
        size = len(json.dumps(meta, ensure_ascii=False, default=str))
    except Exception:
        return {k: v for k, v in meta.items() if k != "timeline"}
    if size <= META_MAX_BYTES:
        return meta
    timeline = list(meta.get("timeline") or [])
    slim = []
    for item in timeline:
        it = dict(item)
        for key in ("text", "input", "output"):
            if isinstance(it.get(key), str) and len(it[key]) > 300:
                it[key] = it[key][:300] + "…"
        slim.append(it)
    meta = {**meta, "timeline": slim[-150:]}
    if len(json.dumps(meta, ensure_ascii=False, default=str)) > META_MAX_BYTES:
        meta.pop("timeline", None)
    return meta
