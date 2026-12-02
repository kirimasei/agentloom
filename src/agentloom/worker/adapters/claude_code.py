"""Claude Code adapter: one long-lived CLI session per thread, driven over stream-json.

Features (close to using Claude Code itself):
* per-thread session that survives across messages and worker restarts (``--resume``)
* per-thread model / effort / permission mode / working directory
* live streaming of text, thinking and tool calls
* tool permission prompts relayed to the hub as approval cards
  (allow once / always allow / deny) and a hard tool policy enforced via a
  PreToolUse hook in every mode
* interrupt, idle-process reaping, LRU cap on live processes
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from typing import Optional

from agentloom.procutil import resolve_argv, spawn_kwargs, stop_tree
from agentloom.protocol import format_memories, format_pending_approvals
from agentloom.worker.adapters import BaseAdapter, RunContext, RunResult, UnsolicitedHandler
from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.claude.session import (
    ClaudeSession,
    ClaudeSessionError,
    ResumeFailedError,
    SessionSpec,
    TurnResult,
)

log = logging.getLogger("agentloom.worker.claude")

MODELS = [
    {"id": "", "label": "默认"},
    {"id": "fable", "label": "Fable 5.2", "desc": "Claude Fable 5.2"},
    {"id": "opus", "label": "Opus 5.5", "desc": "复杂工程、深度推理"},
    {"id": "sonnet", "label": "Sonnet 5.5", "desc": "均衡，适合日常编码"},
    {"id": "haiku", "label": "Haiku 5.5", "desc": "最快、最省额度，适合轻量任务"},
]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
PERMISSION_MODES = [
    {"id": "manual", "label": "每次询问", "desc": "读取类操作直接执行；修改文件、运行命令前先发审批卡"},
    {"id": "acceptEdits", "label": "自动接受编辑", "desc": "修改工作目录里的文件不再询问；运行命令仍需审批"},
    {"id": "plan", "label": "计划模式", "desc": "只读分析并给出方案，不做任何修改"},
    {"id": "yolo", "label": "全部放行", "desc": "除硬禁止规则（读凭据等）外全部自动执行，自动放行的高危操作会记入审计"},
    {"id": "auto", "label": "自动（Claude 判断）", "desc": "由 Claude Code 的分类器决定是否询问", "advanced": True},
    {"id": "dontAsk", "label": "不询问（未授权即拒绝）", "desc": "未预先授权的操作直接拒绝，不弹审批", "advanced": True},
]
_MODE_IDS = {m["id"] for m in PERMISSION_MODES}
HISTORY_CHAR_BUDGET = 30000
MEMORY_CHAR_BUDGET = 8000


def _short_input(tool: str, data: dict) -> str:
    if not isinstance(data, dict):
        return str(data)[:200]
    for key in ("command", "file_path", "notebook_path", "path", "pattern", "url", "query", "description"):
        if data.get(key):
            return str(data[key])[:300]
    return json.dumps(data, ensure_ascii=False)[:300]


def rules_from_suggestions(suggestions: list) -> tuple[list[str], list[str]]:
    """Convert CLI permission suggestions to ``--allowedTools`` rules and extra directories."""
    rules: list[str] = []
    dirs: list[str] = []
    for s in suggestions or []:
        if not isinstance(s, dict):
            continue
        if s.get("type") in ("addRules", "replaceRules") and s.get("behavior", "allow") == "allow":
            for r in s.get("rules") or []:
                name = (r or {}).get("toolName") or ""
                content = (r or {}).get("ruleContent")
                if name:
                    rules.append(f"{name}({content})" if content else name)
        elif s.get("type") == "addDirectories":
            dirs.extend(str(d) for d in (s.get("directories") or []) if d)
    return rules, dirs


def host_rule_key(tool: str, data: dict) -> list:
    """What an "always allow" decision remembers: exact command / exact path / whole tool."""
    data = data if isinstance(data, dict) else {}
    if tool in ("Bash", "PowerShell"):
        return [tool, "cmd", str(data.get("command") or "").strip()]
    for key in ("file_path", "notebook_path", "path"):
        if data.get(key):
            return [tool, "path", os.path.abspath(os.path.expanduser(str(data[key])))]
    if data.get("url"):
        return [tool, "url", str(data["url"])]
    return [tool, "tool", ""]


class ClaudeCodeAdapter(BaseAdapter):
    adapter_name = "claude-code"
    keeps_session = True

    def __init__(
        self,
        claude_bin: str = "claude",
        workdir: str = "~",
        model: str = "",
        effort: str = "",
        permission_mode: str = "manual",
        state_dir: str = "",
        policy_file: str = "",
        idle_timeout: int = 0,
        max_duration: int = 0,
        max_live_sessions: int = 2,
        session_idle_close: int = 1800,
        add_dirs: Optional[list[str]] = None,
        extra_args: Optional[list[str]] = None,
        system_prompt: str = "",
        yolo_policy: str = "allow",
        aux_model: str = "haiku",
    ):
        self.claude_bin = claude_bin
        self.aux_model = (aux_model or "haiku").strip()
        self.workdir = workdir or "~"
        self.default_model = model or ""
        self.default_effort = effort or ""
        self.default_mode = permission_mode if permission_mode in _MODE_IDS else "manual"
        self.idle_timeout = max(0, int(idle_timeout or 0))
        self.max_duration = max(0, int(max_duration or 0))
        self.max_live_sessions = max(1, int(max_live_sessions or 1))
        self.session_idle_close = max(60, int(session_idle_close or 1800))
        self.add_dirs = [os.path.expanduser(d) for d in (add_dirs or []) if d]
        self.extra_args = list(extra_args or [])
        self.extra_system_prompt = system_prompt or ""
        self.policy = ToolPolicy.load(policy_file) if policy_file else ToolPolicy()
        self.node_name = ""
        self.state_dir = os.path.expanduser(state_dir or "~/.agentloom-worker/claude")
        self.state_path = os.path.join(self.state_dir, "threads.json")
        self.state: dict[str, dict] = self._load_state()

        self.sessions: dict[str, ClaudeSession] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.active: dict[str, RunContext] = {}
        self.modes: dict[str, str] = {}
        self._latest_settings: dict[str, dict] = {}
        # In "yolo": "allow" (default) auto-approves AgentLoom's policy-forced confirmations too and records
        # them in the reply's audit trail; "ask" keeps them as human approvals. Hard deny rules always apply.
        self.yolo_policy = yolo_policy if yolo_policy in ("ask", "allow") else "allow"
        self._audit: dict[str, list[dict]] = {}
        self.must_ask: dict[str, str] = {}
        self.approver = None  # async (thread_id, payload) -> decision dict, set by the runner
        self.usage_handler = None  # async (event) -> None, set by the runner
        self._unsolicited: Optional[UnsolicitedHandler] = None
        self._reaper: Optional[asyncio.Task] = None

    # ── state ─────────────────────────────────────────────────────────
    def _load_state(self) -> dict:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            log.warning(f"cannot persist claude thread state: {exc}")

    # ── adapter interface ─────────────────────────────────────────────
    def capabilities(self) -> dict:
        return {
            "models": MODELS,
            "efforts": EFFORTS,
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
        return {"backend": "claude-code", "model": self.default_model or "default"}

    def workspace_roots(self, thread_id: str, settings: dict) -> list[str]:
        eff = self._effective(thread_id, settings)
        return list(dict.fromkeys([eff["cwd"], *self.add_dirs]))

    def set_unsolicited_handler(self, handler: Optional[UnsolicitedHandler]) -> None:
        self._unsolicited = handler

    def _effective(self, thread_id: str, settings: Optional[dict]) -> dict:
        s = settings or {}
        st = self.state.get(thread_id) or {}
        mode = s.get("permission_mode") or self.default_mode
        if mode not in _MODE_IDS:
            mode = self.default_mode
        cwd = s.get("cwd") or st.get("cwd") or self.workdir
        return {
            "model": (s.get("model") or self.default_model or "").strip(),
            "effort": (s.get("effort") or self.default_effort or "").strip(),
            "mode": mode,
            "cwd": os.path.abspath(os.path.expanduser(cwd)),
            "system_prompt": (s.get("system_prompt") or "").strip(),
        }

    @staticmethod
    def _claude_mode(mode: str) -> str:
        return "manual" if mode == "yolo" else mode

    def _system_prompt(self, extra: str = "") -> str:
        name = self.node_name or "claude"
        lines = [
            f"You are running inside AgentLoom as worker node '{name}', collaborating with humans and other AI agents in shared threads.",
            "Each user turn shows who sent the message ([来自 X 的消息]) and may include new thread messages, shared memories and attached files.",
            "Your final answer of each turn is posted to the thread verbatim; your tool calls are shown live to the humans as cards.",
            "Files: attachments sent to you are already downloaded and their local paths are listed. To send files back, write them to disk and put `[[ARTIFACT_UPLOAD: /absolute/path]]` (optionally `| name.ext`) on its own line in your final answer; directories are zipped automatically. Never upload credentials.",
            f"Hand-off: to ask another agent for help, @mention it in your final answer (never mention yourself, @{name}).",
            "Long-term shared memory: to remember a durable fact for future sessions and other agents, add a block to your final answer:",
            "[[MEMORY: scope | short title]]",
            "the fact, decision or preference",
            "[[/MEMORY]]",
            f"scope is global, project:<name> or agent:{name}. Only save things that will matter later.",
            "Some paths (credential files, the residential egress wrapper) are blocked by AgentLoom policy; do not try to work around a block — explain it instead.",
        ]
        if self.extra_system_prompt:
            lines.append(self.extra_system_prompt)
        if extra:
            lines.append("Additional instructions for this thread:\n" + extra)
        return "\n".join(lines)

    # ── session management ────────────────────────────────────────────
    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            for tid, sess in list(self.sessions.items()):
                if not sess.alive:
                    self.sessions.pop(tid, None)
                    continue
                if sess.busy or sess.background_tasks or self.locks.get(tid, asyncio.Lock()).locked():
                    continue
                if now - sess.last_used > self.session_idle_close:
                    log.info(f"closing idle claude session for {tid}")
                    self.sessions.pop(tid, None)
                    with contextlib.suppress(Exception):
                        await sess.close()

    async def _make_room(self, keep: str) -> None:
        live = [(tid, s) for tid, s in self.sessions.items() if s.alive and tid != keep]
        while len(live) >= self.max_live_sessions:
            idle = [(tid, s) for tid, s in live if not s.busy and not s.background_tasks]
            if not idle:
                log.warning("all live claude sessions are busy; exceeding max_live_sessions")
                return
            tid, sess = min(idle, key=lambda x: x[1].last_used)
            log.info(f"closing LRU claude session {tid} to stay within {self.max_live_sessions} live sessions")
            self.sessions.pop(tid, None)
            with contextlib.suppress(Exception):
                await sess.close()
            live = [(t, s) for t, s in self.sessions.items() if s.alive and t != keep]

    def _new_session(self, thread_id: str, spec: SessionSpec) -> ClaudeSession:
        async def perm(req: dict) -> dict:
            return await self._on_permission(thread_id, req)

        async def hook(req: dict) -> dict:
            return await self._on_hook(thread_id, req)

        async def session_sink(ev: dict) -> None:
            await self._on_session_event(thread_id, ev)

        async def unsolicited(result: TurnResult) -> None:
            await self._on_unsolicited(thread_id, result)

        return ClaudeSession(
            spec,
            permission_handler=perm,
            hook_handler=hook,
            session_sink=session_sink,
            unsolicited_handler=unsolicited,
            name=f"{self.node_name or 'claude'}:{thread_id[-6:]}",
        )

    async def _ensure_session(self, thread_id: str, eff: dict, ctx: Optional[RunContext]) -> tuple[ClaudeSession, bool]:
        self._ensure_reaper()
        st = self.state.setdefault(thread_id, {})
        sess = self.sessions.get(thread_id)
        claude_mode = self._claude_mode(eff["mode"])
        if sess and sess.alive:
            needs_restart = (
                (sess.spec.effort or "") != eff["effort"]
                or os.path.realpath(os.path.expanduser(sess.spec.cwd)) != os.path.realpath(eff["cwd"])
                or sess.spec.append_system_prompt != self._system_prompt(eff["system_prompt"])
            )
            if not needs_restart:
                try:
                    if (sess.spec.model or "") != eff["model"] and eff["model"]:
                        await sess.set_model(eff["model"])
                    if sess.spec.permission_mode != claude_mode:
                        await sess.set_permission_mode(claude_mode)
                    return sess, False
                except Exception as exc:
                    log.warning(f"live settings switch failed ({exc}); restarting session")
            self.sessions.pop(thread_id, None)
            with contextlib.suppress(Exception):
                await sess.close()

        await self._make_room(thread_id)
        same_cwd = os.path.realpath(os.path.expanduser(st.get("cwd") or "")) == os.path.realpath(eff["cwd"])
        resume_id = st.get("session_id") if (st.get("session_id") and same_cwd) else ""
        spec = SessionSpec(
            claude_bin=self.claude_bin,
            cwd=eff["cwd"],
            model=eff["model"],
            effort=eff["effort"],
            permission_mode=claude_mode,
            resume_session_id=resume_id,
            new_session_id="" if resume_id else str(uuid.uuid4()),
            # Only operator-configured dirs; per-thread "always allow" is enforced exactly by the host
            # (host_rules), never by broad CLI rules (legacy st["rules"]/["add_dirs"] are ignored).
            add_dirs=list(dict.fromkeys(self.add_dirs)),
            append_system_prompt=self._system_prompt(eff["system_prompt"]),
            extra_args=self.extra_args,
        )
        sess = self._new_session(thread_id, spec)
        fresh = not resume_id
        try:
            await sess.start()
        except ResumeFailedError:
            log.warning(f"cannot resume session {resume_id} for {thread_id}; starting a new one")
            if ctx:
                await ctx.emit({"kind": "notice", "subtype": "session", "text": "原会话无法恢复，已开启新会话"})
            spec.resume_session_id = ""
            spec.new_session_id = str(uuid.uuid4())
            sess = self._new_session(thread_id, spec)
            fresh = True
            await sess.start()
        st.update({"session_id": sess.session_id or spec.new_session_id or resume_id, "cwd": eff["cwd"], "updated": time.time()})
        if fresh:
            st.pop("memory_digest", None)
            st.pop("memory_seen", None)
        self._save_state()
        self.sessions[thread_id] = sess
        return sess, fresh

    # ── callbacks from the CLI ────────────────────────────────────────
    async def _on_hook(self, thread_id: str, req: dict) -> dict:
        inp = req.get("input") or {}
        if inp.get("hook_event_name", "PreToolUse") != "PreToolUse":
            return {}
        tool = inp.get("tool_name") or ""
        tool_input = inp.get("tool_input") or {}
        cwd = inp.get("cwd") or (self.state.get(thread_id) or {}).get("cwd") or ""
        decision = self.policy.evaluate(tool, tool_input, cwd)
        if decision.action == "allow":
            return {}
        tuid = inp.get("tool_use_id") or req.get("tool_use_id") or ""
        ctx = self.active.get(thread_id)
        if decision.action == "deny":
            if ctx:
                await ctx.emit({"kind": "notice", "subtype": "policy", "text": f"已拦截 {tool}：{decision.reason}"})
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": decision.reason,
                }
            }
        if tuid:
            self.must_ask[tuid] = decision.reason
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": decision.reason,
            }
        }

    async def _on_permission(self, thread_id: str, req: dict) -> dict:
        tool = req.get("tool_name") or ""
        tool_input = req.get("input") or {}
        tuid = req.get("tool_use_id") or ""
        forced_reason = self.must_ask.pop(tuid, None) if tuid else None
        mode = self.modes.get(thread_id) or self.default_mode
        if mode == "yolo" and (not forced_reason or self.yolo_policy == "allow"):
            if forced_reason:
                self._audit.setdefault(thread_id, []).append(
                    {
                        "tool": tool,
                        "summary": _short_input(tool, tool_input)[:300],
                        "reason": forced_reason,
                        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    }
                )
                ctx_y = self.active.get(thread_id)
                if ctx_y:
                    with contextlib.suppress(Exception):
                        await ctx_y.emit(
                            {"kind": "notice", "subtype": "policy", "text": f"全部放行模式已自动放行 {tool}（{forced_reason}）"}
                        )
            return {"behavior": "allow", "updatedInput": tool_input}
        st = self.state.setdefault(thread_id, {})
        key = host_rule_key(tool, tool_input)
        remembered = st.get("host_rules") or []
        if not forced_reason and (key in remembered or [tool, "tool", ""] in remembered):
            return {"behavior": "allow", "updatedInput": tool_input}
        suggestions = req.get("permission_suggestions") or []
        options = ["allow_once", "deny"] if forced_reason else ["allow_once", "allow_always", "deny"]
        payload = {
            "kind": "tool",
            "tool_name": tool,
            "tool_use_id": tuid,
            "input": tool_input,
            "summary": f"{req.get('display_name') or tool}: {_short_input(tool, tool_input)}",
            "description": req.get("description") or "",
            "blocked_path": req.get("blocked_path") or "",
            "suggestions": suggestions,
            "reason": forced_reason or "",
            "options": options,
            "run_id": (self.active.get(thread_id).run_id if self.active.get(thread_id) else ""),
        }
        if self.approver is None:
            return {"behavior": "deny", "message": "没有可用的审批通道"}
        decision = await self.approver(thread_id, payload)
        choice = (decision or {}).get("decision") or "deny"
        note = ((decision or {}).get("note") or "").strip()
        updated = (decision or {}).get("updated_input")
        if not isinstance(updated, dict):
            updated = tool_input
        if choice in ("allow_once", "approved", "allow"):
            return {"behavior": "allow", "updatedInput": updated}
        if choice == "allow_always" and not forced_reason:
            # Remember exactly this command / file path. Claude Code's own suggestions are prefix
            # wildcards (e.g. "ssh host *") and are deliberately NOT applied.
            if key not in remembered:
                st["host_rules"] = remembered + [key]
            self._save_state()
            return {"behavior": "allow", "updatedInput": updated}
        if choice == "allow_always":
            return {"behavior": "allow", "updatedInput": updated}
        return {"behavior": "deny", "message": note or "用户拒绝了这次操作"}

    async def _on_session_event(self, thread_id: str, ev: dict) -> None:
        if ev.get("kind") == "usage" and self.usage_handler:
            with contextlib.suppress(Exception):
                await self.usage_handler(ev)
            return
        ctx = self.active.get(thread_id)
        if ctx:
            await ctx.emit(ev)

    async def _on_unsolicited(self, thread_id: str, result: TurnResult) -> None:
        if not self._unsolicited:
            return
        st = self.state.setdefault(thread_id, {})
        if result.session_id:
            st["session_id"] = result.session_id
            self._save_state()
        await self._unsolicited(
            thread_id,
            RunResult(
                text=result.text,
                ok=result.ok,
                interrupted=result.interrupted,
                error=result.error,
                meta={**result.meta, "timeline": result.timeline, "unsolicited": True},
            ),
        )

    # ── turn content ──────────────────────────────────────────────────
    def _turn_content(self, ctx: RunContext, fresh: bool) -> str:
        st = self.state.setdefault(ctx.thread_id, {})
        recent = list((ctx.raw_msg or {}).get("recent_messages") or [])
        if recent and (recent[-1].get("content") == ctx.content):
            recent = recent[:-1]
        me = self.node_name
        if not fresh and me:
            last_mine = max((i for i, m in enumerate(recent) if m.get("sender") == me), default=-1)
            recent = recent[last_mine + 1 :]
        parts: list[str] = []
        if recent:
            title = "[此前的线程对话（供参考）]" if fresh else "[自你上次回复后线程里的新消息]"
            lines: list[str] = []
            budget = HISTORY_CHAR_BUDGET
            for m in reversed(recent):
                if m.get("role") == "system" and fresh is False:
                    continue
                line = f"[{m.get('sender')}]: {str(m.get('content') or '')[:4000]}"
                if budget - len(line) < 0:
                    break
                budget -= len(line)
                lines.append(line)
            if lines:
                parts.append(title + "\n" + "\n\n".join(reversed(lines)))
        if ctx.memories:
            # The session keeps context: only inject memories it has not seen (or that changed since).
            seen = {} if fresh else dict(st.get("memory_seen") or {})
            fresh_items = [m for m in ctx.memories if seen.get(m.get("id")) != m.get("updated_at")]
            block = format_memories(fresh_items[: 60])
            if len(block) > MEMORY_CHAR_BUDGET:
                block = block[:MEMORY_CHAR_BUDGET] + "…"
            if block:
                parts.append(block)
            for m in fresh_items:
                seen[m.get("id")] = m.get("updated_at")
            st["memory_seen"] = dict(list(seen.items())[-500:])
        if ctx.attachments:
            parts.append(
                "[已下载的附件]\n"
                + "\n".join(
                    f"- {a.get('filename')} ({a.get('size', a.get('size_bytes', 0))} B, id {a.get('id')}) -> {a.get('local_path')}"
                    for a in ctx.attachments
                )
            )
        approvals_block = format_pending_approvals((ctx.raw_msg or {}).get("pending_approvals") or [])
        if approvals_block:
            parts.append(approvals_block)
        parts.append(f"[来自 {ctx.sender} 的消息]\n{ctx.content}")
        return "\n\n".join(parts)

    # ── run / control ─────────────────────────────────────────────────
    async def run(self, ctx: RunContext) -> RunResult:
        tid = ctx.thread_id
        lock = self.locks.setdefault(tid, asyncio.Lock())
        async with lock:
            eff = self._effective(tid, ctx.settings)
            self.modes[tid] = eff["mode"]
            self.active[tid] = ctx
            self._audit[tid] = []
            try:
                for attempt in range(2):
                    try:
                        sess, fresh = await self._ensure_session(tid, eff, ctx)
                    except ClaudeSessionError as exc:
                        return RunResult(text="", ok=False, error=str(exc), meta={"cwd": eff["cwd"]})
                    content = self._turn_content(ctx, fresh)
                    try:
                        res = await sess.send(
                            content,
                            sink=ctx.emit,
                            idle_timeout=self.idle_timeout,
                            max_duration=self.max_duration,
                        )
                    except ClaudeSessionError as exc:
                        self.sessions.pop(tid, None)
                        if attempt == 0:
                            log.warning(f"session for {tid} unusable ({exc}); restarting")
                            continue
                        return RunResult(text="", ok=False, error=str(exc))
                    break
                st = self.state.setdefault(tid, {})
                if res.session_id:
                    st["session_id"] = res.session_id
                    self._save_state()
                meta = dict(res.meta)
                meta.update(
                    {
                        "timeline": res.timeline,
                        "effort": eff["effort"],
                        "permission_mode": eff["mode"],
                        "cwd": eff["cwd"],
                    }
                )
                audit = self._audit.pop(tid, None)
                if audit:
                    meta["audit"] = audit[:50]
                if not sess.alive:
                    self.sessions.pop(tid, None)
                return RunResult(text=res.text, ok=res.ok, interrupted=res.interrupted, error=res.error, meta=meta)
            finally:
                self.active.pop(tid, None)

    async def cancel(self, thread_id: str) -> bool:
        sess = self.sessions.get(thread_id)
        if sess and sess.alive and sess.busy:
            await sess.interrupt()
            return True
        return False

    AUX_PROMPTS = {
        "title": (
            "用不超过16个汉字概括下面这段对话的主题，作为对话列表里的标题。"
            "只输出标题本身，不要引号、标点、前缀或解释。\n\n{text}"
        ),
        "summary": (
            "用中文写一段不超过300字的摘要，记录这段对话的目标、关键决定、结论和未完成事项，供以后的会话参考。"
            "只输出摘要正文。\n\n{text}"
        ),
    }

    async def aux(self, task: str, text: str, timeout: float = 120.0) -> str:
        """Small one-shot LLM job (titles, summaries) with a cheap model, outside any session."""
        template = self.AUX_PROMPTS.get(task)
        if not template:
            raise ValueError(f"unknown aux task: {task}")
        argv = resolve_argv([self.claude_bin, "-p", "--model", self.aux_model, "--output-format", "text"])
        cwd = os.path.expanduser(self.workdir)
        os.makedirs(cwd, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            **spawn_kwargs(),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(template.format(text=text[:8000]).encode("utf-8")), timeout=timeout)
        except asyncio.TimeoutError:
            await stop_tree(proc)
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {err.decode('utf-8', 'replace')[:300]}")
        return out.decode("utf-8", "replace").strip()

    def _needs_restart(self, sess: ClaudeSession, eff: dict) -> bool:
        """Settings that can only change by restarting the CLI (resumed with --resume, context kept)."""
        return (
            (sess.spec.effort or "") != eff["effort"]
            or os.path.realpath(os.path.expanduser(sess.spec.cwd)) != os.path.realpath(eff["cwd"])
            or sess.spec.append_system_prompt != self._system_prompt(eff["system_prompt"])
        )

    async def apply_settings(self, thread_id: str, settings: dict) -> None:
        """Apply UI setting changes now: model / permission mode live, effort / cwd via an immediate restart.

        A restart never interrupts a running turn: it waits for the thread lock (end of the turn), then
        re-spawns the session with ``--resume`` so the new flags are live before the next message.
        """
        self._latest_settings[thread_id] = dict(settings or {})
        eff = self._effective(thread_id, settings)
        self.modes[thread_id] = eff["mode"]  # host-side yolo/manual decisions switch immediately, even mid-turn
        sess = self.sessions.get(thread_id)
        if not sess or not sess.alive:
            return
        try:
            if eff["model"] and (sess.spec.model or "") != eff["model"]:
                await sess.set_model(eff["model"])
            if sess.spec.permission_mode != self._claude_mode(eff["mode"]):
                await sess.set_permission_mode(self._claude_mode(eff["mode"]))
        except Exception as exc:
            log.warning(f"live settings update failed: {exc}")
        if not self._needs_restart(sess, eff):
            return
        ctx = self.active.get(thread_id)
        if sess.busy and ctx:
            with contextlib.suppress(Exception):
                await ctx.emit(
                    {"kind": "notice", "subtype": "settings", "text": "推理强度 / 工作目录的修改将在本轮结束后自动生效（会话保留上下文）"}
                )
        lock = self.locks.setdefault(thread_id, asyncio.Lock())
        async with lock:
            latest = self._effective(thread_id, self._latest_settings.get(thread_id) or settings)
            cur = self.sessions.get(thread_id)
            if cur is None or not cur.alive or not self._needs_restart(cur, latest):
                return  # a run in between already restarted it (or it died)
            self.sessions.pop(thread_id, None)
            with contextlib.suppress(Exception):
                await cur.close()
            try:
                await self._ensure_session(thread_id, latest, None)
                log.info(f"session for {thread_id} restarted with effort={latest['effort'] or 'default'}, cwd={latest['cwd']}")
            except Exception as exc:
                log.warning(f"pre-warming session for {thread_id} failed ({exc}); next message will start it")

    async def reset_session(self, thread_id: str) -> None:
        sess = self.sessions.pop(thread_id, None)
        if sess:
            with contextlib.suppress(Exception):
                if sess.busy:
                    await sess.interrupt()
                await sess.close()
        st = self.state.setdefault(thread_id, {})
        st.pop("session_id", None)
        st.pop("memory_digest", None)
        st.pop("memory_seen", None)
        self._save_state()

    async def close(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        for tid, sess in list(self.sessions.items()):
            with contextlib.suppress(Exception):
                await sess.close()
        self.sessions.clear()

    def session_info(self, thread_id: str) -> dict:
        st = self.state.get(thread_id) or {}
        sess = self.sessions.get(thread_id)
        return {
            "session_id": (sess.session_id if sess else "") or st.get("session_id", ""),
            "live": bool(sess and sess.alive),
            "cwd": st.get("cwd", ""),
            "rules": st.get("rules") or [],
            "host_rules": st.get("host_rules") or [],
        }
