"""Codex adapter: AgentLoom threads on one long-lived ``codex app-server`` (JSON-RPC over stdio).

* one Codex thread per AgentLoom thread, resumed across worker restarts (``thread/resume``)
* model / effort / cwd per turn (``turn/start`` overrides), live text, reasoning and tool cards
* every approval Codex asks for goes through AgentLoom: hard policy rules first, then the thread's
  permission mode (manual / acceptEdits / plan / yolo), then a human approval card
* interrupt (``turn/interrupt``), token usage per reply, ChatGPT plan rate limits for the quota bar
* titles and summaries via one-shot ``codex exec`` with a light model

Codex runs commands it classifies as read-only without asking, so AgentLoom's path rules cannot stop
those reads; contain the worker with its OS user and Codex's own sandbox.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from typing import Any, Optional

from agentloom import __version__, pathutil
from agentloom.procutil import resolve_argv, spawn_kwargs, stop_tree
from agentloom.worker.adapters import BaseAdapter, RunContext, RunResult, UnsolicitedHandler
from agentloom.worker.adapters.claude_code import host_rule_key
from agentloom.worker.adapters.session_turn import agentloom_instructions, aux_prompt, build_turn_content
from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.codex.appserver import AppServer, AppServerError, RpcError, UnsupportedRequest

log = logging.getLogger("agentloom.worker.codex")

# Fallback until the live model list (``model/list``) has been cached once; ids as of codex-cli 0.173.0.
MODELS = [
    {"id": "", "label": "默认"},
    {"id": "gpt-6.2-sol", "label": "GPT-6.2-Sol", "desc": "日常编码首选，速度快"},
    {"id": "gpt-6.2-astra", "label": "GPT-6.2-Astra", "desc": "最强，复杂工程与深度推理"},
    {"id": "gpt-6-luna", "label": "GPT-6-Luna", "desc": "最快、最省额度，适合轻量任务"},
]
EFFORT_ORDER = ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
PERMISSION_MODES = [
    {"id": "manual", "label": "每次询问", "desc": "Codex 判定为只读的命令直接执行；改文件、其他命令先发审批卡"},
    {"id": "acceptEdits", "label": "自动接受编辑", "desc": "工作目录内的文件修改不再询问；运行命令仍需审批"},
    {"id": "plan", "label": "计划模式", "desc": "只读分析并给出方案；修改文件和非只读命令一律拒绝"},
    {"id": "yolo", "label": "全部放行", "desc": "除硬禁止规则外全部自动批准，策略要求确认的操作会记入审计"},
]
_MODE_IDS = {m["id"] for m in PERMISSION_MODES}
SANDBOX_MODES = ("workspace-write", "read-only", "danger-full-access")
DEFAULT_AUX_MODEL = "gpt-6-luna"
TOOL_INPUT_PREVIEW = 6000
TOOL_OUTPUT_PREVIEW = 4000
WINDOW_NAMES = {300: "five_hour", 10080: "seven_day"}
LOGIN_HINT = "Codex 未登录：请在该节点上以 worker 的用户执行 `codex login --device-auth`（使用同一个 CODEX_HOME）"


def _clip(value: Any, limit: int) -> str:
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + f"…（已截断，共 {len(s)} 字符）"


def rate_limit_info(snapshot: Optional[dict]) -> dict:
    """Codex ``RateLimitSnapshot`` -> the hub's quota format (``unifiedWindows`` with 0..1 utilization)."""
    snap = snapshot or {}
    windows: dict[str, dict] = {}
    for key in ("primary", "secondary"):
        w = snap.get(key)
        if not isinstance(w, dict) or w.get("usedPercent") is None:
            continue
        mins = w.get("windowDurationMins")
        name = WINDOW_NAMES.get(mins) or (f"{mins}m" if mins else key)
        windows[name] = {"utilization": round(float(w["usedPercent"]) / 100.0, 4), "resetsAt": w.get("resetsAt")}
    resets = [w["resetsAt"] for w in windows.values() if w.get("resetsAt")]
    return {
        "status": "rejected" if snap.get("rateLimitReachedType") else "allowed",
        "resetsAt": min(resets) if resets else None,
        "unifiedWindows": windows,
        "planType": snap.get("planType"),
    }


def usage_from_breakdown(b: Optional[dict]) -> dict:
    """Codex ``TokenUsageBreakdown`` -> the usage keys the hub accumulates (input excludes cached reads)."""
    b = b or {}
    cached = int(b.get("cachedInputTokens") or 0)
    return {
        "input_tokens": max(0, int(b.get("inputTokens") or 0) - cached),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": int(b.get("cacheWriteInputTokens") or 0),
        "output_tokens": int(b.get("outputTokens") or 0),
        "reasoning_output_tokens": int(b.get("reasoningOutputTokens") or 0),
    }


class _Turn:
    def __init__(self, ctx: RunContext, codex_thread: str):
        self.ctx = ctx
        self.codex_thread = codex_thread
        self.turn_id: Optional[str] = None
        self.done = asyncio.Event()
        self.status = ""
        self.error = ""
        self.messages: list[tuple[str, str]] = []  # (phase, text) of completed agent messages
        self.deltas: dict[str, list[str]] = {}
        self.items: dict[str, dict] = {}
        self.timeline: list[dict] = []
        self.tools_used = 0
        self.usage = {k: 0 for k in usage_from_breakdown({})}
        self.context_window: Optional[int] = None
        self._usage_total: Optional[int] = None
        self.started = time.time()
        self.last_activity = time.monotonic()
        self.interrupting = False
        self.last_notice = ""
        self.duration_ms: Optional[int] = None

    def finish(self, status: str, error: str = "") -> None:
        if not self.done.is_set():
            self.status = status
            if error and not self.error:
                self.error = error
            self.done.set()

    def final_text(self) -> str:
        finals = [t for phase, t in self.messages if phase == "final_answer" and t.strip()]
        if finals:
            return finals[-1]
        texts = [t for _phase, t in self.messages if t.strip()]
        if texts:
            return texts[-1]
        return "".join(x for parts in self.deltas.values() for x in parts)


class CodexAdapter(BaseAdapter):
    adapter_name = "codex"
    keeps_session = True

    def __init__(
        self,
        codex_bin: str = "codex",
        workdir: str = "~",
        model: str = "",
        effort: str = "",
        permission_mode: str = "manual",
        sandbox: str = "workspace-write",
        network_access: bool = False,
        state_dir: str = "",
        policy_file: str = "",
        idle_timeout: int = 0,
        max_duration: int = 0,
        add_dirs: Optional[list[str]] = None,
        system_prompt: str = "",
        yolo_policy: str = "allow",
        aux_model: str = DEFAULT_AUX_MODEL,
        aux_effort: str = "low",
        codex_home: str = "",
        extra_args: Optional[list[str]] = None,
    ):
        if sandbox not in SANDBOX_MODES:
            raise ValueError(f"sandbox must be one of {', '.join(SANDBOX_MODES)}")
        self.codex_bin = codex_bin
        self.workdir = workdir or "~"
        self.default_model = model or ""
        self.default_effort = effort or ""
        self.default_mode = permission_mode if permission_mode in _MODE_IDS else "manual"
        self.sandbox = sandbox
        self.network_access = bool(network_access)
        self.idle_timeout = max(0, int(idle_timeout or 0))
        self.max_duration = max(0, int(max_duration or 0))
        self.add_dirs = [os.path.abspath(os.path.expanduser(d)) for d in (add_dirs or []) if d]
        self.extra_system_prompt = system_prompt or ""
        self.yolo_policy = yolo_policy if yolo_policy in ("ask", "allow") else "allow"
        self.aux_model = (aux_model or DEFAULT_AUX_MODEL).strip()
        self.aux_effort = (aux_effort or "low").strip()
        self.codex_home = os.path.expanduser(codex_home) if codex_home else ""
        self.extra_args = list(extra_args or [])
        self.policy = ToolPolicy.load(policy_file) if policy_file else ToolPolicy()
        self.node_name = ""
        self.state_dir = os.path.expanduser(state_dir or "~/.agentloom-worker/codex")
        self.state_path = os.path.join(self.state_dir, "threads.json")
        self.models_path = os.path.join(self.state_dir, "models.json")
        self.state: dict[str, dict] = self._load_json(self.state_path)
        self.model_cache: dict = self._load_json(self.models_path)

        self.server: Optional[AppServer] = None
        self._start_lock: Optional[asyncio.Lock] = None
        self.loaded: set[str] = set()  # codex thread ids loaded in the current app-server process
        self.by_codex: dict[str, str] = {}
        self.turns: dict[str, _Turn] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.modes: dict[str, str] = {}
        self._audit: dict[str, list[dict]] = {}
        self.account: Optional[dict] = None
        self.approver = None  # async (thread_id, payload) -> decision dict, set by the runner
        self.usage_handler = None  # async (event) -> None, set by the runner
        self._unsolicited: Optional[UnsolicitedHandler] = None
        self._bg: set[asyncio.Task] = set()

    # ── persistence ───────────────────────────────────────────────────
    @staticmethod
    def _load_json(path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_json(self, path: str, data: dict) -> None:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning(f"cannot persist codex state {path}: {exc}")

    def _save_state(self) -> None:
        self._save_json(self.state_path, self.state)

    # ── adapter interface ─────────────────────────────────────────────
    def capabilities(self) -> dict:
        models = self.model_cache.get("models") or MODELS
        efforts = self.model_cache.get("efforts") or EFFORTS
        return {
            "models": models,
            "efforts": efforts,
            "permission_modes": PERMISSION_MODES,
            "features": ["stream_events", "approvals", "interrupt", "sessions", "settings", "cwd", "fs", "aux"],
            "defaults": {
                "model": self.default_model,
                "effort": self.default_effort,
                "permission_mode": self.default_mode,
                "cwd": self.workdir,
            },
        }

    def build_meta(self) -> dict:
        return {"backend": "codex", "model": self.default_model or "default", "sandbox": self.sandbox}

    def workspace_roots(self, thread_id: str, settings: dict) -> list[str]:
        eff = self._effective(thread_id, settings)
        return list(dict.fromkeys([eff["cwd"], *self.add_dirs]))

    def set_unsolicited_handler(self, handler: Optional[UnsolicitedHandler]) -> None:
        self._unsolicited = handler

    def _effective(self, thread_id: str, settings: Optional[dict]) -> dict:
        s = settings or {}
        mode = s.get("permission_mode") or self.default_mode
        if mode not in _MODE_IDS:
            mode = self.default_mode
        cwd = s.get("cwd") or (self.state.get(thread_id) or {}).get("cwd") or self.workdir
        return {
            "model": (s.get("model") or self.default_model or "").strip(),
            "effort": (s.get("effort") or self.default_effort or "").strip(),
            "mode": mode,
            "cwd": os.path.abspath(os.path.expanduser(cwd)),
            "system_prompt": (s.get("system_prompt") or "").strip(),
        }

    def _env(self) -> dict:
        env = dict(os.environ)
        if self.codex_home:
            os.makedirs(self.codex_home, exist_ok=True)
            env["CODEX_HOME"] = self.codex_home
        return env

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    # ── app-server lifecycle ──────────────────────────────────────────
    async def _server(self) -> AppServer:
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self.server and self.server.alive:
                return self.server
            self.loaded.clear()
            cwd = os.path.abspath(os.path.expanduser(self.workdir))
            srv = AppServer(
                [self.codex_bin, "app-server", *self.extra_args],
                cwd=cwd,
                on_notification=self._on_notification,
                on_request=self._on_request,
                env=self._env(),
                client_version=__version__,
            )
            try:
                await srv.start()
            except OSError as exc:
                raise AppServerError(f"cannot start codex app-server ({self.codex_bin}): {exc}") from exc
            self.server = srv
            log.info(f"codex app-server started: {srv.server_info.get('userAgent', '')}")
            await self._refresh_account()
            self._spawn_bg(self._refresh_models())
            return srv

    async def _refresh_account(self) -> None:
        if not self.server:
            return
        try:
            self.account = await self.server.request("account/read", {}, timeout=30)
        except AppServerError as exc:
            log.warning(f"codex account/read failed: {exc}")
            return
        if self._login_error() or not self.usage_handler:
            return
        with contextlib.suppress(Exception):
            res = await self.server.request("account/rateLimits/read", {}, timeout=30)
            await self.usage_handler({"kind": "usage", "rate_limit": rate_limit_info((res or {}).get("rateLimits"))})

    def _login_error(self) -> str:
        acc = self.account or {}
        if self.account is not None and acc.get("account") is None and acc.get("requiresOpenaiAuth"):
            return LOGIN_HINT
        return ""

    async def _refresh_models(self) -> None:
        try:
            res = await self.server.request("model/list", {}, timeout=60) if self.server else None
        except AppServerError as exc:
            log.debug(f"codex model/list failed: {exc}")
            return
        data = [m for m in (res or {}).get("data") or [] if isinstance(m, dict) and not m.get("hidden")]
        if not data:
            return
        models = [{"id": "", "label": "默认"}] + [
            {"id": m.get("id") or m.get("model"), "label": m.get("displayName") or m.get("id"), "desc": m.get("description") or ""}
            for m in data
        ]
        found = {e.get("reasoningEffort") for m in data for e in (m.get("supportedReasoningEfforts") or [])}
        efforts = [e for e in EFFORT_ORDER if e in found] + sorted(e for e in found if e and e not in EFFORT_ORDER)
        self.model_cache = {"models": models, "efforts": efforts or EFFORTS, "updated": time.time()}
        self._save_json(self.models_path, self.model_cache)

    # ── threads ───────────────────────────────────────────────────────
    def _instructions(self, thread_extra: str) -> str:
        return agentloom_instructions(self.node_name or "codex", self.extra_system_prompt, thread_extra)

    def _sandbox_policy(self) -> dict:
        if self.sandbox == "danger-full-access":
            return {"type": "dangerFullAccess"}
        if self.sandbox == "read-only":
            return {"type": "readOnly", "networkAccess": self.network_access}
        return {
            "type": "workspaceWrite",
            "writableRoots": list(self.add_dirs),
            "networkAccess": self.network_access,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        }

    async def _ensure_thread(self, srv: AppServer, tid: str, eff: dict, ctx: RunContext) -> tuple[str, bool]:
        st = self.state.setdefault(tid, {})
        instructions = self._instructions(eff["system_prompt"])
        digest = hashlib.sha256(instructions.encode("utf-8")).hexdigest()[:16]
        cid = st.get("codex_thread") or ""
        if cid and st.get("instructions_digest") != digest:
            await ctx.emit({"kind": "notice", "subtype": "session", "text": "会话指令已更新，已开启新的 Codex 会话（附上此前的对话）"})
            cid = ""
        if cid and cid in self.loaded:
            return cid, False
        params: dict = {"cwd": eff["cwd"], "approvalPolicy": "untrusted", "sandbox": self.sandbox, "developerInstructions": instructions}
        if eff["model"]:
            params["model"] = eff["model"]
        if cid:
            try:
                await srv.request("thread/resume", {"threadId": cid, "excludeTurns": True, **params}, timeout=60)
                self.loaded.add(cid)
                self.by_codex[cid] = tid
                return cid, False
            except RpcError as exc:
                log.warning(f"cannot resume codex thread {cid} for {tid}: {exc}")
                await ctx.emit({"kind": "notice", "subtype": "session", "text": "原 Codex 会话无法恢复，已开启新会话"})
        res = await srv.request("thread/start", params, timeout=60)
        cid = ((res or {}).get("thread") or {}).get("id") or ""
        if not cid:
            raise AppServerError("thread/start returned no thread id")
        st.update({"codex_thread": cid, "instructions_digest": digest, "updated": time.time()})
        st.pop("memory_seen", None)
        self._save_state()
        self.loaded.add(cid)
        self.by_codex[cid] = tid
        return cid, True

    # ── run / control ─────────────────────────────────────────────────
    async def run(self, ctx: RunContext) -> RunResult:
        tid = ctx.thread_id
        lock = self.locks.setdefault(tid, asyncio.Lock())
        async with lock:
            eff = self._effective(tid, ctx.settings)
            self.modes[tid] = eff["mode"]
            self._audit[tid] = []
            base_meta = {"effort": eff["effort"], "permission_mode": eff["mode"], "cwd": eff["cwd"]}
            try:
                srv = await self._server()
                if self._login_error():
                    await self._refresh_account()
                    if self._login_error():
                        return RunResult(text="", ok=False, error=LOGIN_HINT, meta=base_meta)
                cid, fresh = await self._ensure_thread(srv, tid, eff, ctx)
                st = self.state.setdefault(tid, {})
                st["cwd"] = eff["cwd"]
                content = build_turn_content(ctx, st, self.node_name, fresh)
                await ctx.emit(
                    {"kind": "session", "session_id": cid, "model": eff["model"] or "default", "permission_mode": eff["mode"], "cwd": eff["cwd"]}
                )
                turn = _Turn(ctx, cid)
                self.turns[tid] = turn
                params: dict = {
                    "threadId": cid,
                    "input": [{"type": "text", "text": content, "text_elements": []}],
                    "cwd": eff["cwd"],
                    "approvalPolicy": "untrusted",
                    "sandboxPolicy": self._sandbox_policy(),
                }
                if eff["model"]:
                    params["model"] = eff["model"]
                if eff["effort"]:
                    params["effort"] = eff["effort"]
                res = await srv.request("turn/start", params, timeout=60)
                turn.turn_id = turn.turn_id or (((res or {}).get("turn") or {}).get("id"))
                await self._wait_turn(turn)
                self._save_state()
                return self._result(turn, eff, cid)
            except AppServerError as exc:
                self.loaded.discard((self.state.get(tid) or {}).get("codex_thread", ""))
                return RunResult(text="", ok=False, error=str(exc), meta=base_meta)
            finally:
                self.turns.pop(tid, None)

    async def _wait_turn(self, turn: _Turn) -> None:
        interrupt_deadline: Optional[float] = None
        while not turn.done.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(turn.done.wait(), timeout=2.0)
            if turn.done.is_set():
                return
            now = time.monotonic()
            reason = ""
            if self.idle_timeout and now - turn.last_activity > self.idle_timeout:
                reason = f"超过 {self.idle_timeout} 秒没有任何输出"
            elif self.max_duration and time.time() - turn.started > self.max_duration:
                reason = f"超过单轮时长上限 {self.max_duration} 秒"
            if reason and not turn.interrupting:
                await turn.ctx.emit({"kind": "notice", "subtype": "timeout", "text": reason + "，已自动中断"})
                await self._interrupt(turn)
            if turn.interrupting:
                interrupt_deadline = interrupt_deadline or now + 60
                if now > interrupt_deadline:
                    turn.finish("interrupted", "Codex 未在 60 秒内响应中断")

    async def _interrupt(self, turn: _Turn) -> bool:
        turn.interrupting = True
        if not (self.server and self.server.alive and turn.turn_id):
            return False
        try:
            await self.server.request("turn/interrupt", {"threadId": turn.codex_thread, "turnId": turn.turn_id}, timeout=30)
            return True
        except AppServerError as exc:
            log.warning(f"turn/interrupt failed: {exc}")
            return False

    def _result(self, turn: _Turn, eff: dict, cid: str) -> RunResult:
        meta = {
            "session_id": cid,
            "turn_id": turn.turn_id,
            "model": eff["model"] or "default",
            "effort": eff["effort"],
            "permission_mode": eff["mode"],
            "cwd": eff["cwd"],
            "duration_ms": turn.duration_ms or int((time.time() - turn.started) * 1000),
            "usage": dict(turn.usage),
            "context_window": turn.context_window,
            "timeline": turn.timeline[-200:],
            "tools_used": turn.tools_used,
        }
        audit = self._audit.pop(turn.ctx.thread_id, None)
        if audit:
            meta["audit"] = audit[:50]
        interrupted = turn.status == "interrupted"
        ok = turn.status == "completed" or interrupted
        error = "" if ok else (turn.error or f"Codex 回合结束状态：{turn.status or 'unknown'}")
        if "401" in error and "Unauthorized" in error:
            error = LOGIN_HINT + f"（{error[:300]}）"
        return RunResult(text=turn.final_text(), ok=ok, interrupted=interrupted, error=error, meta=meta)

    async def cancel(self, thread_id: str) -> bool:
        turn = self.turns.get(thread_id)
        if not turn or turn.done.is_set():
            return False
        return await self._interrupt(turn)

    async def apply_settings(self, thread_id: str, settings: dict) -> None:
        """Model / effort / cwd are sent with every turn; the permission mode is decided host-side, so it
        switches immediately, even for approvals of the running turn."""
        self.modes[thread_id] = self._effective(thread_id, settings)["mode"]

    async def reset_session(self, thread_id: str) -> None:
        turn = self.turns.get(thread_id)
        if turn and not turn.done.is_set():
            await self._interrupt(turn)
        st = self.state.setdefault(thread_id, {})
        old = st.pop("codex_thread", None)
        st.pop("instructions_digest", None)
        st.pop("memory_seen", None)
        if old:
            self.loaded.discard(old)
            self.by_codex.pop(old, None)
        self._save_state()

    async def close(self) -> None:
        for task in list(self._bg):
            task.cancel()
        if self.server:
            await self.server.close()
        self.server = None
        self.loaded.clear()

    def session_info(self, thread_id: str) -> dict:
        st = self.state.get(thread_id) or {}
        cid = st.get("codex_thread", "")
        return {"session_id": cid, "live": bool(cid and cid in self.loaded), "cwd": st.get("cwd", ""), "host_rules": st.get("host_rules") or []}

    # ── notifications ─────────────────────────────────────────────────
    async def _on_notification(self, method: str, params: dict) -> None:
        if method == "agentloom/exited":
            self.loaded.clear()
            msg = "codex app-server 意外退出" + (f"：{params.get('stderr')}" if params.get("stderr") else "")
            for turn in list(self.turns.values()):
                turn.finish("failed", msg[:800])
            return
        if method == "account/rateLimits/updated":
            if self.usage_handler:
                await self.usage_handler({"kind": "usage", "rate_limit": rate_limit_info(params.get("rateLimits"))})
            return
        if method == "account/updated":
            self._spawn_bg(self._refresh_account())
            return
        if method == "serverRequest/resolved":
            if self.server:
                self.server.cancel_request(params.get("requestId"))
            return
        tid = self.by_codex.get(str(params.get("threadId") or ""))
        turn = self.turns.get(tid) if tid else None
        if turn is None:
            return
        turn_id = params.get("turnId") or ((params.get("turn") or {}).get("id"))
        if turn_id and turn.turn_id and turn_id != turn.turn_id:
            return
        turn.last_activity = time.monotonic()
        emit = turn.ctx.emit
        if method == "turn/started":
            turn.turn_id = turn.turn_id or turn_id
        elif method == "turn/completed":
            t = params.get("turn") or {}
            turn.turn_id = turn.turn_id or t.get("id")
            turn.duration_ms = t.get("durationMs")
            err = (t.get("error") or {}).get("message") or ""
            await emit({"kind": "result", "ok": t.get("status") == "completed", "interrupted": t.get("status") == "interrupted", "meta": {}})
            turn.finish(t.get("status") or "completed", err)
        elif method == "item/agentMessage/delta":
            delta = params.get("delta") or ""
            if delta:
                turn.deltas.setdefault(params.get("itemId") or "", []).append(delta)
                await emit({"kind": "text", "delta": delta})
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            if params.get("delta"):
                await emit({"kind": "thinking", "delta": params["delta"]})
        elif method == "item/started":
            await self._item_started(turn, params.get("item") or {})
        elif method == "item/completed":
            await self._item_completed(turn, params.get("item") or {})
        elif method == "turn/plan/updated":
            todos = [
                {"content": s.get("step") or "", "status": {"inProgress": "in_progress"}.get(s.get("status"), s.get("status") or "pending")}
                for s in params.get("plan") or []
                if isinstance(s, dict)
            ]
            pid = f"plan:{turn.turn_id}:{len(turn.timeline)}"
            await emit({"kind": "tool_start", "id": pid, "name": "TodoWrite", "input": {"todos": todos}, "parent": None})
            await emit({"kind": "tool_end", "id": pid, "name": "TodoWrite", "is_error": False, "output": "", "parent": None})
        elif method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage") or {}
            total = ((tu.get("total") or {}).get("totalTokens"))
            if total is not None and total != turn._usage_total:
                turn._usage_total = total
                for k, v in usage_from_breakdown(tu.get("last")).items():
                    turn.usage[k] = turn.usage.get(k, 0) + v
            turn.context_window = tu.get("modelContextWindow") or turn.context_window
        elif method == "error":
            err = (params.get("error") or {}).get("message") or "error"
            if params.get("willRetry"):
                note = f"Codex 请求重试中：{err[:200]}"
                if note != turn.last_notice:
                    turn.last_notice = note
                    await emit({"kind": "notice", "subtype": "api_retry", "text": note})
            else:
                turn.error = err[:1000]

    async def _item_started(self, turn: _Turn, item: dict) -> None:
        kind, iid = item.get("type"), item.get("id") or ""
        if iid:
            turn.items[iid] = item
        tool = self._tool_view(item)
        if kind == "reasoning":
            await turn.ctx.emit({"kind": "thinking_start"})
        elif kind == "contextCompaction":
            await turn.ctx.emit({"kind": "notice", "subtype": "compact_boundary", "text": "上下文已自动压缩"})
        elif tool:
            name, inp = tool
            turn.timeline.append({"type": "tool", "id": iid, "name": name, "input": _clip(inp, 2000)})
            preview = inp if len(json.dumps(inp, ensure_ascii=False, default=str)) <= TOOL_INPUT_PREVIEW else {"_truncated": _clip(inp, TOOL_INPUT_PREVIEW)}
            await turn.ctx.emit({"kind": "tool_start", "id": iid, "name": name, "input": preview, "parent": None})

    async def _item_completed(self, turn: _Turn, item: dict) -> None:
        kind, iid = item.get("type"), item.get("id") or ""
        if kind == "agentMessage":
            text = str(item.get("text") or "")
            if iid not in turn.deltas and text:
                await turn.ctx.emit({"kind": "text", "delta": text})
            turn.deltas.pop(iid, None)
            if text.strip():
                turn.messages.append((item.get("phase") or "", text))
                turn.timeline.append({"type": "text", "text": text})
            return
        tool = self._tool_view(item)
        if not tool:
            return
        name, _inp = tool
        ok, output = self._tool_outcome(item)
        turn.tools_used += 1
        for entry in reversed(turn.timeline):
            if entry.get("type") == "tool" and entry.get("id") == iid:
                entry["ok"] = ok
                entry["output"] = _clip(output, 1500)
                break
        await turn.ctx.emit(
            {"kind": "tool_end", "id": iid, "name": name, "is_error": not ok, "output": _clip(output, TOOL_OUTPUT_PREVIEW), "parent": None}
        )

    @staticmethod
    def _tool_view(item: dict) -> Optional[tuple[str, dict]]:
        kind = item.get("type")
        if kind == "commandExecution":
            return "Bash", {"command": item.get("command") or "", "description": f"cwd: {item.get('cwd')}" if item.get("cwd") else ""}
        if kind == "fileChange":
            changes = [
                {"path": c.get("path") or "", "kind": ((c.get("kind") or {}).get("type") or "update"), "diff": _clip(c.get("diff") or "", 20000)}
                for c in item.get("changes") or []
                if isinstance(c, dict)
            ]
            first = changes[0]["path"] if changes else ""
            label = first + (f"（另 {len(changes) - 1} 个文件）" if len(changes) > 1 else "")
            return "ApplyPatch", {"file_path": label, "changes": changes}
        if kind == "mcpToolCall":
            args = item.get("arguments")
            return f"mcp__{item.get('server')}__{item.get('tool')}", args if isinstance(args, dict) else {"arguments": args}
        if kind == "webSearch":
            return "WebSearch", {"query": item.get("query") or ""}
        if kind == "dynamicToolCall":
            args = item.get("arguments")
            return str(item.get("tool") or "tool"), args if isinstance(args, dict) else {"arguments": args}
        return None

    @staticmethod
    def _tool_outcome(item: dict) -> tuple[bool, str]:
        kind, status = item.get("type"), item.get("status")
        if kind == "commandExecution":
            code = item.get("exitCode")
            out = str(item.get("aggregatedOutput") or "")
            if status == "declined":
                return False, "已拒绝执行"
            return status == "completed" and code in (0, None), out + (f"\n(exit {code})" if code not in (0, None) else "")
        if kind == "fileChange":
            n = len(item.get("changes") or [])
            if status == "declined":
                return False, "已拒绝修改"
            return status == "completed", f"{n} 个文件已修改" if status == "completed" else f"修改失败（{status}）"
        if kind == "mcpToolCall":
            if item.get("error"):
                return False, str((item.get("error") or {}).get("message") or "error")
            content = ((item.get("result") or {}).get("content")) or []
            texts = [c.get("text") for c in content if isinstance(c, dict) and c.get("text")]
            return status == "completed", "\n".join(texts) or _clip(content, 2000)
        if kind == "dynamicToolCall":
            return bool(item.get("success", status == "completed")), _clip(item.get("contentItems") or "", 2000)
        return status in (None, "completed"), ""

    # ── approvals ─────────────────────────────────────────────────────
    async def _on_request(self, method: str, params: dict) -> Any:
        if method == "item/commandExecution/requestApproval":
            return {"decision": await self._decide_command(params)}
        if method == "item/fileChange/requestApproval":
            return {"decision": await self._decide_patch(params)}
        log.warning(f"codex server request {method} is not supported; answered with an error")
        raise UnsupportedRequest(method)

    def _thread_for(self, params: dict) -> tuple[str, Optional[_Turn]]:
        tid = self.by_codex.get(str(params.get("threadId") or ""), "")
        return tid, self.turns.get(tid) if tid else None

    async def _notice(self, turn: Optional[_Turn], subtype: str, text: str) -> None:
        if turn:
            with contextlib.suppress(Exception):
                await turn.ctx.emit({"kind": "notice", "subtype": subtype, "text": text})

    async def _decide_command(self, params: dict) -> str:
        tid, turn = self._thread_for(params)
        command = str(params.get("command") or "")
        cwd = str(params.get("cwd") or (self.state.get(tid) or {}).get("cwd") or "")
        tool_input = {"command": command, "description": str(params.get("reason") or "")}
        if not tid:
            return "decline"
        decision = self.policy.evaluate("Bash", {"command": command}, cwd)
        if decision.action == "deny":
            await self._notice(turn, "policy", f"已拦截命令：{decision.reason}")
            return "decline"
        keys = [host_rule_key("Bash", {"command": command})]
        return await self._decide(tid, turn, "Bash", tool_input, keys, decision, params, in_workspace=False)

    async def _decide_patch(self, params: dict) -> str:
        tid, turn = self._thread_for(params)
        if not tid:
            return "decline"
        item = (turn.items.get(params.get("itemId") or "") if turn else None) or {}
        _name, tool_input = self._tool_view({**item, "type": "fileChange"}) or ("ApplyPatch", {"changes": []})
        tool_input["description"] = str(params.get("reason") or "")
        cwd = (self.state.get(tid) or {}).get("cwd") or ""
        paths = [os.path.abspath(os.path.join(cwd, c["path"])) if cwd else c["path"] for c in tool_input.get("changes") or []]
        if params.get("grantRoot"):
            paths.append(str(params["grantRoot"]))
        worst = None
        for p in paths:
            d = self.policy.evaluate("Write", {"file_path": p}, cwd)
            if d.action == "deny":
                await self._notice(turn, "policy", f"已拦截文件修改 {p}：{d.reason}")
                return "decline"
            if d.action == "ask":
                worst = d
        roots = self.workspace_roots(tid, {"cwd": cwd} if cwd else {})
        inside = bool(paths) and all(any(pathutil.is_within(pathutil.real(p), pathutil.real(r)) for r in roots) for p in paths)
        keys = [host_rule_key("Write", {"file_path": p}) for p in paths]
        return await self._decide(tid, turn, "ApplyPatch", tool_input, keys, worst, params, in_workspace=inside)

    async def _decide(
        self, tid: str, turn: Optional[_Turn], tool: str, tool_input: dict, keys: list[list], decision, params: dict,
        in_workspace: bool,
    ) -> str:
        """Mode and "always allow" rules first, then a human card. ``keys`` are the host rules this request needs."""
        forced = decision.reason if (decision is not None and decision.action == "ask") else ""
        mode = self.modes.get(tid) or self.default_mode
        summary = tool_input.get("command") or tool_input.get("file_path") or tool
        if mode == "plan":
            await self._notice(turn, "policy", f"计划模式：已拒绝 {tool} {summary[:120]}")
            return "decline"
        if mode == "yolo" and (not forced or self.yolo_policy == "allow"):
            if forced:
                self._audit.setdefault(tid, []).append(
                    {"tool": tool, "summary": str(summary)[:300], "reason": forced, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
                )
                await self._notice(turn, "policy", f"全部放行模式已自动放行 {tool}（{forced}）")
            return "accept"
        if mode == "acceptEdits" and tool == "ApplyPatch" and in_workspace and not forced:
            return "accept"
        st = self.state.setdefault(tid, {})
        remembered = st.get("host_rules") or []
        if not forced and keys and all(k in remembered for k in keys):
            return "accept"
        if self.approver is None:
            return "decline"
        payload = {
            "kind": "tool",
            "tool_name": tool,
            "tool_use_id": params.get("itemId") or "",
            "input": tool_input,
            "summary": f"{tool}: {str(summary)[:300]}",
            "description": tool_input.get("description") or "",
            "reason": forced,
            "options": ["allow_once", "deny"] if forced else ["allow_once", "allow_always", "deny"],
            "run_id": turn.ctx.run_id if turn else "",
        }
        res = await self.approver(tid, payload)
        choice = (res or {}).get("decision") or "deny"
        if choice in ("allow_once", "approved", "allow"):
            return "accept"
        if choice == "allow_always":
            if not forced:
                st["host_rules"] = remembered + [k for k in keys if k not in remembered]
                self._save_state()
            return "accept"
        return "decline"

    # ── aux (titles / summaries) ──────────────────────────────────────
    async def aux(self, task: str, text: str, timeout: float = 120.0) -> str:
        """One-shot ``codex exec`` with the light model, outside any thread, nothing persisted."""
        prompt = aux_prompt(task, text)
        fd, out_path = tempfile.mkstemp(prefix="agentloom-codex-aux-", suffix=".txt")
        os.close(fd)
        argv = resolve_argv(
            [
                self.codex_bin, "exec", "--ephemeral", "--skip-git-repo-check", "--color", "never",
                "-s", "read-only", "-c", 'approval_policy="never"', "-c", f'model_reasoning_effort="{self.aux_effort}"',
                "-m", self.aux_model, "-o", out_path, "-",
            ]
        )
        cwd = os.path.abspath(os.path.expanduser(self.workdir))
        os.makedirs(cwd, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=self._env(),
                **spawn_kwargs(),
            )
            try:
                _out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=timeout)
            except asyncio.TimeoutError:
                await stop_tree(proc)
                raise
            if proc.returncode != 0:
                raise RuntimeError(f"codex exec exited {proc.returncode}: {err.decode('utf-8', 'replace')[-300:]}")
            with open(out_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        finally:
            with contextlib.suppress(OSError):
                os.remove(out_path)
