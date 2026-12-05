"""FastAPI Hub server for AgentLoom with SQLite persistence, RBAC, and node ACLs."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agentloom import __version__
from agentloom.hub.auth import AuthManager, Principal
from agentloom.hub.config import HubConfig
from agentloom.hub.memory import find_similar, find_stale_memories, plan_dedupe, select_for_injection
from agentloom.hub.threadmeta import CATEGORIES as THREAD_CATEGORIES, classify, clean_llm_title, rule_title
from agentloom.hub.db import HubDatabase
from agentloom.protocol import (
    build_mcp_config_snippet,
    build_worker_command,
    extract_mentions,
    infer_role,
    make_topic,
    normalize_memory_scope,
)

log = logging.getLogger("agentloom.hub")
STATIC_DIR = Path(__file__).resolve().parent / "static"
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
INDEX_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
#: content types that may be rendered inline by the browser (never HTML/SVG/JS)
INLINE_SAFE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/bmp",
    "application/pdf",
    "text/plain",
    "audio/mpeg",
    "audio/wav",
    "video/mp4",
    "video/webm",
}
TEXT_LIKE_TYPES = ("text/", "application/json", "application/xml", "application/x-yaml", "application/javascript")
SETTINGS_KEYS = {
    "model": 80,
    "effort": 20,
    "permission_mode": 40,
    "cwd": 1024,
    "project": 64,
    "system_prompt": 8000,
}
APPROVAL_DECISIONS = {
    "approved": ("approved", "allow_once"),
    "allow_once": ("approved", "allow_once"),
    "allow": ("approved", "allow_once"),
    "allow_always": ("approved", "allow_always"),
    "rejected": ("rejected", "deny"),
    "deny": ("rejected", "deny"),
}


class LoginRateLimiter:
    """Sliding-window rate limiter for failed auth attempts per client IP."""

    def __init__(self, max_failures: int = 10, window_seconds: int = 60):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def client_ip(request: Request) -> str:
        xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if xff:
            return xff
        return request.client.host if request.client else "unknown"

    def _prune(self, ip: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [ts for ts in self._failures.get(ip, []) if ts > cutoff]
        if recent:
            self._failures[ip] = recent
        else:
            self._failures.pop(ip, None)
        return recent

    def check(self, request: Request) -> None:
        now = time.time()
        ip = self.client_ip(request)
        recent = self._prune(ip, now)
        if len(recent) >= self.max_failures:
            retry_after = max(1, int(self.window_seconds - (now - recent[0])))
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts; try again later",
                headers={"Retry-After": str(retry_after)},
            )

    def record_failure(self, request: Request) -> None:
        now = time.time()
        ip = self.client_ip(request)
        recent = self._prune(ip, now)
        recent.append(now)
        self._failures[ip] = recent

    def reset(self, request: Request) -> None:
        self._failures.pop(self.client_ip(request), None)


def normalize_hex_color(value: Any) -> Optional[str]:
    if isinstance(value, str):
        v = value.strip()
        if HEX_COLOR_RE.match(v):
            return v.lower()
    return None


def sanitize_agent_meta(meta: Optional[dict]) -> dict:
    if not isinstance(meta, dict):
        return {}
    cleaned = dict(meta)
    if "color" in cleaned:
        norm = normalize_hex_color(cleaned["color"])
        if norm:
            cleaned["color"] = norm
        else:
            cleaned.pop("color", None)
    caps = cleaned.get("adapter_caps")
    if caps is not None and (not isinstance(caps, dict) or len(json.dumps(caps, default=str)) > 20000):
        cleaned.pop("adapter_caps", None)
    return cleaned


def sanitize_filename(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]+", "_", base).strip(". ")
    return (cleaned or "artifact.bin")[:160]


def clean_settings(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key, limit in SETTINGS_KEYS.items():
        if key in raw and raw[key] is not None:
            val = str(raw[key]).strip()[:limit]
            if val:
                out[key] = val
    return out


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip_meta(msg: dict) -> dict:
    return {k: v for k, v in msg.items() if k != "meta"}


class AgentStats:
    def __init__(self, max_replies_per_hour: int):
        self.max_replies_per_hour = max_replies_per_hour
        self.recent_replies: dict[int, int] = defaultdict(int)
        self.total_replies = 0
        self.total_messages = 0

    def can_reply(self) -> bool:
        if self.max_replies_per_hour <= 0:
            return True
        hour_bucket = int(time.time()) // 3600
        return self.recent_replies.get(hour_bucket, 0) < self.max_replies_per_hour

    def record_reply(self) -> None:
        hour_bucket = int(time.time()) // 3600
        self.recent_replies[hour_bucket] = self.recent_replies.get(hour_bucket, 0) + 1
        self.total_replies += 1

    def cleanup(self) -> None:
        hour_bucket = int(time.time()) // 3600
        for bucket in [k for k in self.recent_replies if hour_bucket - k > 2]:
            del self.recent_replies[bucket]


class Thread:
    """A collaboration thread. Only the last ``tail_limit`` messages live in memory."""

    def __init__(self, thread_id: str, initiator: str, topic: str = "", max_rounds: int = 0, tail_limit: int = 300):
        self.id = thread_id
        self.participants: set[str] = set()
        if initiator:
            self.participants.add(initiator)
        self.messages: list[dict] = []
        self.message_count = 0
        self.round_count = 0
        self.max_rounds = max_rounds
        self.tail_limit = max(20, tail_limit)
        self.manually_closed = False
        self.created_at = datetime.now(timezone.utc)
        self.topic = topic
        self.last_activity = datetime.now(timezone.utc)
        self.agent_senders: set[str] = set()
        self.mentioned: set[str] = set()
        self.agent_hops = 0
        self.category = ""  # work | chore | archived
        self.pinned = False
        self.topic_source = ""  # auto | llm | manual
        self.usage: dict = {}

    @property
    def is_closed(self) -> bool:
        return self.manually_closed or (self.max_rounds > 0 and self.round_count >= self.max_rounds)

    @property
    def tail_start(self) -> int:
        """Absolute index of ``self.messages[0]``."""
        return self.message_count - len(self.messages)

    def add_message(
        self,
        sender: str,
        content: str,
        mentions: list[str],
        role: Optional[str] = None,
        meta: Optional[dict] = None,
    ) -> dict:
        resolved_role = role or infer_role(sender)
        msg_obj = {
            "sender": sender,
            "role": resolved_role,
            "content": content,
            "mentions": mentions,
            "timestamp": _utcnow(),
        }
        if meta:
            msg_obj["meta"] = meta
        self.messages.append(msg_obj)
        if len(self.messages) > self.tail_limit:
            del self.messages[: len(self.messages) - self.tail_limit]
        self.message_count += 1
        self.round_count += 1
        self.last_activity = datetime.now(timezone.utc)
        if sender and sender != "system":
            self.participants.add(sender)
        if resolved_role == "agent":
            self.agent_senders.add(sender)
        self.mentioned.update(mentions or [])
        return msg_obj

    def snapshot_tuple(self) -> tuple:
        return (
            self.id,
            self.topic,
            json.dumps(sorted(list(self.participants)), ensure_ascii=False),
            self.round_count,
            1 if self.manually_closed else 0,
            self.created_at.isoformat(),
            self.last_activity.isoformat(),
            self.category or "",
            1 if self.pinned else 0,
            self.topic_source or "",
            json.dumps(self.usage or {}, ensure_ascii=False),
        )

    def add_usage(self, agent: str, meta: Optional[dict]) -> bool:
        """Accumulate token/cost usage reported with an agent reply."""
        if not isinstance(meta, dict):
            return False
        u = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
        cost = meta.get("cost_usd")
        if not u and not isinstance(cost, (int, float)):
            return False
        keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

        def _bump(d: dict) -> None:
            for k in keys:
                try:
                    d[k] = int(d.get(k) or 0) + int(u.get(k) or 0)
                except (TypeError, ValueError):
                    pass
            if isinstance(cost, (int, float)):
                d["cost_usd"] = round(float(d.get("cost_usd") or 0) + float(cost), 6)
            d["turns"] = int(d.get("turns") or 0) + 1

        _bump(self.usage)
        by = self.usage.setdefault("by_agent", {})
        _bump(by.setdefault(agent, {}))
        return True

    def to_dict(self) -> dict:
        last_msg = None
        if self.messages:
            m = self.messages[-1]
            last_msg = {
                "sender": m["sender"],
                "role": m.get("role", infer_role(m["sender"])),
                "preview": m["content"][:160],
                "timestamp": m["timestamp"],
            }
        return {
            "id": self.id,
            "participants": sorted(list(self.participants)),
            "round_count": self.round_count,
            "max_rounds": self.max_rounds,
            "topic": self.topic,
            "is_closed": self.is_closed,
            "created_at": self.created_at.isoformat(),
            "last_activity": self.last_activity.isoformat(),
            "message_count": self.message_count,
            "last_message": last_msg,
            "category": self.category or "work",
            "pinned": self.pinned,
            "topic_source": self.topic_source,
            "usage": self.usage,
        }


class SendRequest(BaseModel):
    sender: str = "local-agent"
    role: str = "mcp"
    content: str
    thread_id: Optional[str] = None
    mentions: Optional[list[str]] = None
    wait_for_reply: bool = False
    timeout: int = 120
    settings: Optional[dict] = None


class RenameThreadRequest(BaseModel):
    topic: Optional[str] = None
    category: Optional[str] = None
    pinned: Optional[bool] = None


class ControlRequest(BaseModel):
    action: str


class UpdateAgentMetaRequest(BaseModel):
    """None = leave unchanged, "" = drop the admin override (fall back to what the worker reports)."""
    color: Optional[str] = None
    region: Optional[str] = None
    mono: Optional[str] = None


class CreateTokenRequest(BaseModel):
    name: str
    role: str = "operator"
    allowed_agents: list[str] = ["*"]
    kind: str = ""


class UpdateTokenRequest(BaseModel):
    kind: str


class NodeDefaultsRequest(BaseModel):
    """None = unchanged, "" = remove (fall back to the worker's own default)."""
    model: Optional[str] = None
    effort: Optional[str] = None
    permission_mode: Optional[str] = None


class AgentApprovalGrantRequest(BaseModel):
    approvers: list[str]
    minutes: int = 120
    max_decisions: int = 20


class ArtifactUploadRequest(BaseModel):
    filename: str
    content_base64: Optional[str] = None
    content_text: Optional[str] = None
    thread_id: Optional[str] = None
    content_type: str = "application/octet-stream"


class UploadInitRequest(BaseModel):
    filename: str
    size: int
    content_type: str = "application/octet-stream"
    thread_id: Optional[str] = None
    sha256: Optional[str] = None


class CreateApprovalRequest(BaseModel):
    action: str
    summary: str
    thread_id: Optional[str] = None
    target_agent: str = ""
    payload: Optional[dict] = None


class DecideApprovalRequest(BaseModel):
    decision: str
    note: str = ""
    updated_input: Optional[dict] = None


class ThreadSettingsRequest(BaseModel):
    agent: str = ""
    settings: dict = {}
    replace: bool = False


class AgentTargetRequest(BaseModel):
    agent: Optional[str] = None


class FsWriteRequest(BaseModel):
    agent: str
    path: str
    content: str = ""
    expected_mtime: Optional[float] = None


class FsExportRequest(BaseModel):
    agent: str
    path: str


class MemoryCreateRequest(BaseModel):
    content: str
    title: str = ""
    scope: str = "global"
    tags: list[str] = []
    pinned: bool = False
    thread_id: Optional[str] = None
    #: update an existing memory with the same title / near-identical content instead of adding a duplicate
    dedupe: bool = False
    #: id of a memory (same scope) this one replaces
    supersedes: str = ""


class MemoryDedupeRequest(BaseModel):
    threshold: float = 0.6
    dry_run: bool = True
    scopes: Optional[list[str]] = None


class MemoryPruneRequest(BaseModel):
    max_age_days: int = 45
    dry_run: bool = True
    scopes: Optional[list[str]] = None


class HookClaimRequest(BaseModel):
    task_id: Optional[str] = None


class HookCompleteRequest(BaseModel):
    task_id: str
    reply: Optional[str] = None
    status: str = "done"


class MemoryUpdateRequest(BaseModel):
    content: Optional[str] = None
    title: Optional[str] = None
    scope: Optional[str] = None
    tags: Optional[list[str]] = None
    pinned: Optional[bool] = None
    #: "" restores a superseded memory
    superseded_by: Optional[str] = None


class HubState:
    def __init__(self, cfg: HubConfig):
        self.cfg = cfg
        self.db = HubDatabase(cfg.db_path)
        self._auth: Optional[AuthManager] = None

        self.agents: dict[str, dict] = {}
        self.connected_agents: dict[WebSocket, str] = {}
        self.connected_humans: dict[WebSocket, tuple[str, Principal]] = {}
        self.ws_token_ids: dict[WebSocket, str] = {}
        self.threads: dict[str, Thread] = {}
        self.thread_settings: dict[str, dict[str, dict]] = {}
        self.thread_waiters: dict[str, list[asyncio.Event]] = defaultdict(list)
        self.approval_waiters: dict[str, list[asyncio.Event]] = defaultdict(list)
        self.approval_worker_requests: dict[str, tuple[str, str]] = {}
        self.worker_request_approvals: dict[tuple[str, str], str] = {}
        self.upload_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.fs_pending: dict[str, asyncio.Future] = {}
        # Admin-set display overrides (region/color/mono); persisted and win over worker-reported meta.
        self.agent_profiles: dict[str, dict] = {}
        # Per-thread human grants allowing named agents to decide each other's approvals.
        self.approval_grants: dict[str, dict] = {}
        # Admin-set per-node defaults (model/effort/permission_mode) below thread settings.
        self.node_defaults: dict[str, dict] = {}
        # Auxiliary one-shot LLM tasks (titles, summaries) run on an aux-capable node.
        self.aux_pending: dict[str, asyncio.Future] = {}
        self.title_requested: set[str] = set()
        # Hook-driven external cloud agents (e.g. Muse): virtual online nodes backed by a persistent queue.
        self.hook_agents_path = os.path.join(cfg.data_dir, "hook_agents.json")
        self.hook_tasks_path = os.path.join(cfg.data_dir, "hook_tasks.json")
        self.hook_agents: dict[str, dict] = {}
        self.hook_tasks: list[dict] = []
        self._load_hook_state()

    def _load_hook_state(self) -> None:
        try:
            if os.path.isfile(self.hook_agents_path):
                data = json.loads(open(self.hook_agents_path, "r", encoding="utf-8").read())
                if isinstance(data, dict):
                    for raw_name, raw_cfg in data.items():
                        name = str(raw_name or "").strip()
                        if not name or not isinstance(raw_cfg, dict):
                            continue
                        secret = str(raw_cfg.get("signal_secret") or "").strip()
                        if len(secret) < 16:
                            continue
                        self.hook_agents[name] = {
                            "signal_secret": secret,
                            "region": str(raw_cfg.get("region") or f"{name} · Hook Agent"),
                            "color": str(raw_cfg.get("color") or "#f59e0b"),
                            "mono": str(raw_cfg.get("mono") or name[:2].upper())[:2].upper(),
                            "capabilities": [str(x) for x in (raw_cfg.get("capabilities") or ["hook-queue"]) if x],
                        }
                        self.agents[name] = {
                            "ws": None,
                            "meta": {
                                "backend": "hook-queue",
                                "version": __version__,
                                "region": self.hook_agents[name]["region"],
                                "color": self.hook_agents[name]["color"],
                                "mono": self.hook_agents[name]["mono"],
                                "capabilities": self.hook_agents[name]["capabilities"],
                            },
                            "connected_at": _utcnow(),
                            "last_seen": time.time(),
                            "working": None,
                            "stats": AgentStats(self.cfg.max_replies_per_hour),
                            "usage": None,
                        }
        except Exception as exc:
            log.warning(f"Failed loading hook_agents.json: {exc}")
        try:
            if os.path.isfile(self.hook_tasks_path):
                rows = json.loads(open(self.hook_tasks_path, "r", encoding="utf-8").read())
                if isinstance(rows, list):
                    self.hook_tasks = [r for r in rows if isinstance(r, dict)][-200:]
        except Exception as exc:
            log.warning(f"Failed loading hook_tasks.json: {exc}")

    def _save_hook_tasks(self) -> None:
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            tmp = self.hook_tasks_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.hook_tasks[-200:], f, ensure_ascii=False, indent=1, default=str)
            os.replace(tmp, self.hook_tasks_path)
        except OSError as exc:
            log.warning(f"Failed saving hook_tasks.json: {exc}")

    def enqueue_hook_task(
        self,
        agent_name: str,
        thread: Thread,
        sender: str,
        content: str,
        recent_messages: list[dict],
        artifacts: list[dict],
    ) -> dict:
        task = {
            "task_id": f"htask_{int(time.time())}_{secrets.token_hex(4)}",
            "agent": agent_name,
            "thread_id": thread.id,
            "topic": thread.topic,
            "sender": sender,
            "content": content,
            "recent_messages": recent_messages[-10:],
            "artifacts": artifacts,
            "status": "pending",
            "created_at": _utcnow(),
            "claimed_at": None,
            "completed_at": None,
        }
        self.hook_tasks.append(task)
        self._save_hook_tasks()
        return task

    def pending_hook_ids(self, agent_name: str) -> list[str]:
        return [t["task_id"] for t in self.hook_tasks if t.get("agent") == agent_name and t.get("status") == "pending"]

    def claim_hook_task(self, agent_name: str, task_id: Optional[str] = None) -> Optional[dict]:
        for t in self.hook_tasks:
            if t.get("agent") != agent_name or t.get("status") != "pending":
                continue
            if task_id and t.get("task_id") != task_id:
                continue
            t["status"] = "claimed"
            t["claimed_at"] = _utcnow()
            self._save_hook_tasks()
            return dict(t)
        return None

    def complete_hook_task(self, agent_name: str, task_id: str, status: str = "done") -> Optional[dict]:
        norm = "failed" if str(status or "").lower() in ("failed", "error") else "done"
        for t in self.hook_tasks:
            if t.get("agent") == agent_name and t.get("task_id") == task_id:
                t["status"] = norm
                t["completed_at"] = _utcnow()
                self._save_hook_tasks()
                return dict(t)
        return None

    async def archive_idle_chores(self, now: Optional[datetime] = None) -> int:
        """Move 杂活 threads idle for ``archive_chore_days`` to 归档 (pinned ones stay)."""
        if self.cfg.archive_chore_days <= 0:
            return 0
        horizon = (now or datetime.now(timezone.utc)) - timedelta(days=self.cfg.archive_chore_days)
        moved = 0
        for t in list(self.threads.values()):
            if t.category == "chore" and not t.pinned and t.last_activity < horizon:
                t.category = "archived"
                await self.save_thread(t)
                await self.broadcast_thread_update(t)
                moved += 1
        return moved

    def pick_aux_agent(self, prefer: str = "") -> Optional[str]:
        cands = [
            n for n in self.agents
            if self.is_agent_online(n)
            and "aux" in ((((self.agents[n].get("meta") or {}).get("adapter_caps")) or {}).get("features") or [])
        ]
        for want in (self.cfg.aux_agent, prefer):
            if want and want in cands:
                return want
        return cands[0] if cands else None

    async def aux_call(self, agent: str, task: str, text: str, timeout: float = 120.0) -> Optional[str]:
        req_id = f"aux_{secrets.token_hex(6)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.aux_pending[req_id] = fut
        try:
            sent = await self.send_to_agent(agent, {"type": "aux_task", "request_id": req_id, "task": task, "text": text[:8000]})
            if not sent:
                return None
            res = await asyncio.wait_for(fut, timeout=timeout)
            return (res.get("text") or "").strip() if res.get("ok") else None
        except asyncio.TimeoutError:
            log.warning(f"aux task {task} on {agent} timed out")
            return None
        finally:
            self.aux_pending.pop(req_id, None)

    @staticmethod
    def _conversation_excerpt(thread: "Thread", limit: int = 3000) -> str:
        lines = []
        for m in thread.messages:
            if m.get("role") == "system":
                continue
            who = "回复" if m.get("role") == "agent" else "用户"
            lines.append(f"[{who} {m.get('sender')}] {str(m.get('content') or '')[:1500]}")
            if sum(len(x) for x in lines) > limit:
                break
        return "\n".join(lines)[:limit]

    async def request_llm_title(self, thread: "Thread", replied_by: str = "") -> None:
        if not self.cfg.auto_title or thread.topic_source == "manual" or thread.id in self.title_requested:
            return
        agent = self.pick_aux_agent(replied_by)
        if not agent:
            return  # try again after a later reply
        self.title_requested.add(thread.id)
        raw = await self.aux_call(agent, "title", self._conversation_excerpt(thread, 3000))
        title = clean_llm_title(raw or "")
        if not title or thread.topic_source == "manual":
            return
        thread.topic = title
        thread.topic_source = "llm"
        await self.save_thread(thread)
        await self.broadcast_thread_update(thread)

    async def summarize_thread(self, thread: "Thread") -> Optional[dict]:
        """L2 episodic memory: a short summary of a finished thread (project scope if set, else the thread)."""
        if not self.cfg.auto_summary or thread.message_count < 4:
            return None
        agent = self.pick_aux_agent()
        if not agent:
            return None
        text = await self.aux_call(agent, "summary", self._conversation_excerpt(thread, 7000), timeout=180.0)
        if not text:
            return None
        project = ((self.thread_settings.get(thread.id) or {}).get("") or {}).get("project", "")
        scope = f"project:{project}" if project else f"thread:{thread.id}"
        mem, _action = await self.save_memory(
            scope, f"对话摘要：{thread.topic or thread.id}"[:120], text, created_by=agent, thread_id=thread.id,
            merge_similar=False,
        )
        return mem

    # ── agent-to-agent approvals ──────────────────────────────────────
    def active_grant(self, thread_id: Optional[str]) -> Optional[dict]:
        g = self.approval_grants.get(thread_id or "")
        if not g:
            return None
        if g.get("expires_at") and time.time() > g["expires_at"]:
            return None
        if g.get("max_decisions") and g.get("used", 0) >= g["max_decisions"]:
            return None
        return g

    def grant_view(self, thread_id: str) -> Optional[dict]:
        g = self.approval_grants.get(thread_id)
        if not g:
            return None
        out = dict(g)
        out["active"] = self.active_grant(thread_id) is not None
        out["remaining_seconds"] = max(0, int(g["expires_at"] - time.time())) if g.get("expires_at") else None
        return out

    @staticmethod
    def approval_is_high_risk(approval: dict) -> bool:
        """Policy-forced tool asks, pattern gates and explicitly high-risk requests always need a human."""
        payload = approval.get("payload") or {}
        return bool(
            payload.get("risk") == "high"
            or payload.get("kind") == "pattern"
            or (payload.get("reason") or "").strip()
            or (approval.get("action") or "").startswith("pattern:")
        )

    def agent_decision_error(self, decider: str, approval: dict) -> Optional[str]:
        """Why ``decider`` (an AI agent) may NOT decide ``approval``; None if allowed."""
        tid = approval.get("thread_id")
        if not tid:
            return "不属于任何线程的审批只能由人类处理"
        grant = self.active_grant(tid)
        if not grant:
            return "该线程未开启智能体互审（或已过期/次数已用完），需要人类审批"
        approvers = grant.get("approvers") or []
        if "*" not in approvers and decider not in approvers:
            return f"{decider} 不在该线程的互审名单中"
        if decider in ((approval.get("target_agent") or ""), (approval.get("requester") or "")):
            return "不能审批自己发起或针对自己的请求"
        if self.approval_is_high_risk(approval):
            return "高危操作（策略强制确认 / 规则命中 / risk=high）只能由人类审批"
        return None

    async def pending_approvals_for_agent(self, agent: str, thread_id: str) -> list[dict]:
        if not self.active_grant(thread_id):
            return []
        rows = await self.db.run(self.db.list_approvals_sync, "pending", thread_id, 20)
        out = []
        for a in rows:
            if self.agent_decision_error(agent, a) is None:
                payload = a.get("payload") or {}
                out.append(
                    {
                        "id": a["id"],
                        "requester": a["requester"],
                        "target_agent": a["target_agent"],
                        "action": a["action"],
                        "summary": a["summary"],
                        "tool_name": payload.get("tool_name") or "",
                        "input": json.dumps(payload.get("input"), ensure_ascii=False, default=str)[:1500]
                        if payload.get("input") is not None
                        else "",
                        "created_at": a["created_at"],
                    }
                )
        return out

    async def fs_call(self, agent: str, request: dict, timeout: float = 30.0) -> dict:
        """Relay a workspace file request to a worker and wait for its fs_response."""
        if not self.is_agent_online(agent):
            raise HTTPException(status_code=409, detail=f"节点 {agent} 不在线")
        caps = ((self.agents.get(agent) or {}).get("meta") or {}).get("adapter_caps") or {}
        if "fs" not in (caps.get("features") or []):
            raise HTTPException(status_code=409, detail=f"节点 {agent} 不支持文件面板（需要 v0.4.1+ 的 claude 适配器）")
        req_id = f"fs_{secrets.token_hex(6)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.fs_pending[req_id] = fut
        try:
            if not await self.send_to_agent(agent, {"type": "fs_request", "request_id": req_id, **request}):
                raise HTTPException(status_code=502, detail="发送到节点失败")
            msg = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="节点响应超时")
        finally:
            self.fs_pending.pop(req_id, None)
        if not msg.get("ok"):
            raise HTTPException(status_code=400, detail=str(msg.get("error") or "操作失败")[:500])
        return msg.get("result") or {}

    @property
    def auth(self) -> AuthManager:
        if self._auth is None:
            admin_token, generated = self.cfg.resolve_admin_token()
            if generated:
                log.info(f"Generated root admin token saved to {self.cfg.admin_token_path}")
            self._auth = AuthManager(admin_token=admin_token, db=self.db)
        return self._auth

    def new_thread(self, thread_id: str, initiator: str, topic: str) -> Thread:
        return Thread(thread_id, initiator, topic, max_rounds=self.cfg.max_rounds, tail_limit=self.cfg.memory_tail)

    def ensure_agent(self, name: str, role: str = "agent", meta: Optional[dict] = None) -> dict:
        clean_meta = sanitize_agent_meta(meta)
        if name not in self.agents:
            self.agents[name] = {
                "name": name,
                "role": role,
                "meta": clean_meta,
                "last_seen": time.time(),
                "stats": AgentStats(self.cfg.max_replies_per_hour),
                "working": None,
                "usage": None,
            }
        else:
            self.agents[name]["last_seen"] = time.time()
            if clean_meta:
                self.agents[name]["meta"].update(clean_meta)
                if "adapter_caps" not in clean_meta:
                    self.agents[name]["meta"].pop("adapter_caps", None)
        return self.agents[name]

    def agent_protocol(self, name: str) -> int:
        try:
            return int(((self.agents.get(name) or {}).get("meta") or {}).get("protocol") or 0)
        except (TypeError, ValueError):
            return 0

    def known_mentions_for_message(self, msg_obj: dict) -> list[str]:
        sender = msg_obj.get("sender")
        raw = msg_obj.get("mentions")
        if not raw:
            raw = extract_mentions(msg_obj.get("content", ""), exclude=sender)
        seen: set[str] = set()
        known: list[str] = []
        for m in raw:
            if m != sender and m in self.agents and m not in seen:
                seen.add(m)
                known.append(m)
        return known

    def serialize_message(self, msg_obj: dict) -> dict:
        out = dict(msg_obj)
        out["mentions"] = self.known_mentions_for_message(msg_obj)
        return out

    def get_agent_ws(self, agent_name: str) -> Optional[WebSocket]:
        for ws, name in list(self.connected_agents.items()):
            if name == agent_name:
                return ws
        return None

    def is_agent_online(self, name: str) -> bool:
        if name in self.hook_agents:
            return True
        info = self.agents.get(name)
        if not info:
            return False
        ws = self.get_agent_ws(name)
        return ws is not None and (time.time() - info["last_seen"] < self.cfg.agent_alive_timeout)

    def build_agents_snapshot(self, principal: Optional[Principal] = None) -> dict:
        now = time.time()
        result = {}
        for name, info in self.agents.items():
            if principal and not principal.can_access_agent(name):
                continue
            online = self.is_agent_online(name)
            working = info.get("working") if online else None
            if working:
                working = {k: v for k, v in working.items() if k != "preview"} | {
                    "preview": (working.get("preview") or "")[-600:]
                }
            result[name] = {
                "online": online,
                "last_seen": info["last_seen"],
                "last_seen_ago": int(now - info["last_seen"]),
                "total_replies": info["stats"].total_replies,
                "total_messages": info["stats"].total_messages,
                "can_reply": info["stats"].can_reply(),
                "meta": {**(info.get("meta") or {}), **(self.agent_profiles.get(name) or {})},
                "node_defaults": self.node_defaults.get(name) or {},
                "working": working,
                "usage": info.get("usage"),
            }
        return result

    def can_view_thread(self, principal: Principal, thread: Thread) -> bool:
        if principal.is_admin or "*" in principal.allowed_agents:
            return True
        agent_participants = set(thread.agent_senders)
        for p in thread.participants:
            if p in self.agents:
                agent_participants.add(p)
        for men in thread.mentioned:
            if not principal.can_access_agent(men):
                return False
        if any(not principal.can_access_agent(a) for a in agent_participants):
            return False
        return any(principal.can_access_agent(a) for a in agent_participants) or principal.name in thread.participants

    def notify_thread_waiters(self, thread_id: str) -> None:
        for ev in list(self.thread_waiters.get(thread_id, [])):
            ev.set()

    def notify_approval_waiters(self, approval_id: str) -> None:
        for ev in list(self.approval_waiters.get(approval_id, [])):
            ev.set()

    def can_view_artifact(self, principal: Principal, artifact: dict) -> bool:
        if principal.is_admin or "*" in principal.allowed_agents:
            return True
        tid = artifact.get("thread_id")
        if tid:
            t = self.threads.get(tid)
            return bool(t and self.can_view_thread(principal, t))
        return principal.name == artifact.get("uploader")

    def can_view_approval(self, principal: Principal, approval: dict) -> bool:
        if principal.is_admin or "*" in principal.allowed_agents:
            return True
        target_agent = (approval.get("target_agent") or "").strip()
        if target_agent and not principal.can_access_agent(target_agent):
            return False
        tid = approval.get("thread_id")
        if tid:
            t = self.threads.get(tid)
            return bool(t and self.can_view_thread(principal, t))
        return principal.name == approval.get("requester") or (
            bool(target_agent) and principal.can_access_agent(target_agent)
        )

    def can_view_memory(self, principal: Principal, memory: dict) -> bool:
        if principal.is_admin or "*" in principal.allowed_agents:
            return True
        scope = memory.get("scope") or "global"
        if scope.startswith("agent:"):
            return principal.can_access_agent(scope[6:])
        if scope.startswith("thread:"):
            t = self.threads.get(scope[7:])
            return bool(t and self.can_view_thread(principal, t))
        return True

    # ── settings & memories ───────────────────────────────────────────
    def effective_settings(self, thread_id: str, agent: str) -> dict:
        """thread (agent-specific) > thread (common) > node defaults > the worker's own CLI defaults."""
        per_thread = self.thread_settings.get(thread_id) or {}
        out = dict(self.node_defaults.get(agent) or {})
        out.update(per_thread.get("") or {})
        out.update(per_thread.get(agent) or {})
        return out

    async def update_thread_settings(self, thread: Thread, agent: str, raw: dict, replace: bool = False) -> dict:
        incoming = clean_settings(raw)
        per_thread = self.thread_settings.setdefault(thread.id, {})
        current = {} if replace else dict(per_thread.get(agent) or {})
        for key in SETTINGS_KEYS:
            if key in (raw or {}):
                if key in incoming:
                    current[key] = incoming[key]
                else:
                    current.pop(key, None)
        per_thread[agent] = current
        await self.db.run(self.db.put_thread_settings_sync, thread.id, agent, current)
        await self.send_to_humans(
            {"type": "thread_settings", "thread_id": thread.id, "agent": agent, "settings": current}, thread=thread
        )
        return current

    async def memories_for(self, agent: str, thread_id: str, project: str = "", query: str = "") -> list[dict]:
        """Layered injection: core (pinned) memories always, then the ones most relevant to ``query``."""
        if self.cfg.inject_memories <= 0:
            return []
        scopes = ["global", f"agent:{agent}", f"thread:{thread_id}"]
        proj = ""
        if project:
            proj = normalize_memory_scope("project:" + project)[8:]
            scopes.append(f"project:{proj}")
        rows = await self.db.run(self.db.list_memories_sync, scopes, "", 1000)
        picked = select_for_injection(
            rows,
            query,
            thread_id=thread_id,
            project=proj,
            core_budget=self.cfg.inject_core_chars,
            budget=self.cfg.inject_memory_chars,
            max_items=self.cfg.inject_memories,
        )
        if picked:
            await self.db.run(self.db.mark_memories_used_sync, [m["id"] for m in picked])
        return [
            {
                "id": m["id"],
                "scope": m["scope"],
                "title": m["title"],
                "content": m["content"],
                "tier": m.get("tier", "relevant"),
                "updated_at": m.get("updated_at", ""),
            }
            for m in picked
        ]

    async def save_memory(
        self,
        scope: str,
        title: str,
        content: str,
        created_by: str,
        thread_id: Optional[str] = None,
        supersedes: str = "",
        pin: bool = False,
        merge_similar: bool = True,
        tags: Optional[list[str]] = None,
    ) -> tuple[dict, str]:
        """Write a memory without creating duplicates. Returns (memory, action):
        ``updated`` (explicit supersedes or same title), ``merged`` (near-duplicate content) or ``inserted``."""
        scope = normalize_memory_scope(scope or "global")
        title = (title or content.splitlines()[0])[:120]
        content = content[:50000]
        target: Optional[dict] = None
        action = "inserted"
        if supersedes:
            cand = await self.db.run(self.db.get_memory_sync, supersedes)
            if cand and cand.get("scope") == scope and not cand.get("superseded_by"):
                target, action = cand, "updated"
        if target is None:
            cand = await self.db.run(self.db.find_memory_by_title_sync, scope, title)
            if cand:
                target, action = cand, "updated"
        if target is None and merge_similar:
            same_scope = await self.db.run(self.db.list_memories_sync, [scope], "", 1000)
            cand = find_similar(content, title, same_scope)
            if cand:
                target, action = cand, "merged"
        if target is not None:
            fields: dict = {"content": content}
            if action == "updated":
                fields["title"] = title
            if pin:
                fields["pinned"] = True
            mem = await self.db.run(self.db.update_memory_sync, target["id"], fields, created_by)
        else:
            rec = {
                "id": f"mem_{int(time.time())}_{secrets.token_hex(4)}",
                "scope": scope,
                "title": title,
                "content": content,
                "tags": tags or [],
                "created_by": created_by,
                "thread_id": thread_id,
                "pinned": bool(pin),
            }
            mem = await self.db.run(self.db.insert_memory_sync, rec)
        await self.send_to_humans({"type": "memory_updated", "memory": mem})
        return mem, action

    # ── persistence ───────────────────────────────────────────────────
    async def save_thread(self, thread: Thread) -> None:
        await self.db.run(self.db.save_thread_sync, thread.snapshot_tuple())

    async def save_thread_and_message(self, thread: Thread, msg_obj: dict) -> str:
        msg_id = await self.db.run(self.db.save_thread_and_message_sync, thread.snapshot_tuple(), thread.id, msg_obj)
        msg_obj["id"] = msg_id
        return msg_id

    def load_threads_from_db(self) -> None:
        rows = self.db.load_threads_sync(self.cfg.memory_tail)
        for row in rows:
            t = self.new_thread(row["id"], "", row["topic"])
            t.participants = set(row["participants"])
            t.round_count = row["round_count"]
            t.manually_closed = row["is_closed"]
            t.created_at = datetime.fromisoformat(row["created_at"])
            t.last_activity = datetime.fromisoformat(row["last_activity"])
            t.messages = row["messages"]
            t.message_count = row["message_count"]
            t.agent_senders = set(row["agent_senders"])
            t.category = row.get("category") or ""
            t.pinned = bool(row.get("pinned"))
            t.topic_source = row.get("topic_source") or ""
            t.usage = row.get("usage") or {}
            if not t.category:  # legacy thread: classify once from its topic
                t.category = classify(t.topic or "", "human")
                self.db.save_thread_sync(t.snapshot_tuple())
            t.mentioned = set(row["mentioned"])
            self.threads[t.id] = t
        self.thread_settings = self.db.load_all_thread_settings_sync()
        log.info(f"Loaded {len(self.threads)} threads from SQLite")

    async def messages_since(self, thread: Thread, index: int) -> list[dict]:
        index = max(0, index)
        if index >= thread.tail_start:
            return thread.messages[index - thread.tail_start :]
        return await self.db.run(self.db.get_messages_from_sync, thread.id, index, 100000)

    # ── fan-out ───────────────────────────────────────────────────────
    async def send_to_humans(
        self,
        payload_obj: dict,
        thread: Optional[Thread] = None,
        agent_scope: Optional[str] = None,
    ) -> None:
        payload = json.dumps(payload_obj, ensure_ascii=False, default=str)
        dead = []
        for ws, (_, principal) in list(self.connected_humans.items()):
            if agent_scope and not principal.can_access_agent(agent_scope):
                continue
            if thread and not self.can_view_thread(principal, thread):
                continue
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.connected_humans.pop(ws, None)
            self.ws_token_ids.pop(ws, None)

    # Back-compat alias: UI events only go to humans now (agents never used them).
    send_to_agents_and_humans = send_to_humans

    async def send_to_agent(self, agent: str, payload_obj: dict) -> bool:
        ws = self.get_agent_ws(agent)
        if not ws:
            return False
        try:
            await ws.send_text(json.dumps(payload_obj, ensure_ascii=False, default=str))
            return True
        except Exception as exc:
            log.warning(f"send to agent {agent} failed: {exc}")
            return False

    async def broadcast_agents_update(self) -> None:
        dead_agents = []
        agent_payload = json.dumps({"type": "agents_update", "agents": self.build_agents_snapshot()}, ensure_ascii=False)
        for ws in list(self.connected_agents.keys()):
            try:
                await ws.send_text(agent_payload)
            except Exception:
                dead_agents.append(ws)
        for ws in dead_agents:
            self.connected_agents.pop(ws, None)
            self.ws_token_ids.pop(ws, None)

        dead_humans = []
        for ws, (_, principal) in list(self.connected_humans.items()):
            human_payload = json.dumps(
                {"type": "agents_update", "agents": self.build_agents_snapshot(principal)}, ensure_ascii=False
            )
            try:
                await ws.send_text(human_payload)
            except Exception:
                dead_humans.append(ws)
        for ws in dead_humans:
            self.connected_humans.pop(ws, None)
            self.ws_token_ids.pop(ws, None)

    async def broadcast_message(
        self,
        sender: str,
        content: str,
        mentions: list[str],
        thread_id: Optional[str] = None,
        role: Optional[str] = None,
        thread: Optional[Thread] = None,
        stream_id: Optional[str] = None,
        msg_id: Optional[str] = None,
        meta: Optional[dict] = None,
    ) -> None:
        target_thread = thread or (self.threads.get(thread_id) if thread_id else None)
        known_mentions = self.known_mentions_for_message({"sender": sender, "content": content, "mentions": mentions})
        payload = {
            "type": "broadcast",
            "sender": sender,
            "role": role or infer_role(sender),
            "content": content,
            "mentions": known_mentions,
            "thread_id": thread_id,
            "timestamp": _utcnow(),
        }
        if msg_id is not None:
            payload["id"] = msg_id
        if stream_id:
            payload["stream_id"] = stream_id
        if meta:
            payload["meta"] = meta
        await self.send_to_humans(payload, thread=target_thread)

    async def system_note(self, thread: Thread, text: str, persist: bool = False) -> None:
        """Post a system line to a thread (persisted only when ``persist``)."""
        if persist:
            msg_obj = thread.add_message("system", text, [], role="system")
            await self.save_thread_and_message(thread, msg_obj)
            await self.broadcast_message("system", text, [], thread.id, role="system", thread=thread, msg_id=msg_obj.get("id"))
        else:
            await self.broadcast_message("system", text, [], thread.id, role="system", thread=thread)

    def thread_dict(self, thread: Thread) -> dict:
        d = thread.to_dict()
        common = (self.thread_settings.get(thread.id) or {}).get("") or {}
        d["project"] = common.get("project", "")
        d["agent_approvals"] = self.grant_view(thread.id)
        return d

    async def broadcast_thread_update(self, thread: Thread) -> None:
        await self.send_to_humans({"type": "thread_update", "thread": self.thread_dict(thread)}, thread=thread)

    async def deliver_to_agents(self, sender: str, content: str, mentions: list[str], thread: Thread) -> list[str]:
        delivered = []
        recent_msgs = [_strip_meta(m) for m in thread.messages[-self.cfg.recent_context_limit :]]
        thread_artifacts = await self.db.run(self.db.list_artifacts_sync, thread.id, 50)
        for mentioned in mentions:
            if mentioned == sender:
                continue
            if mentioned in self.hook_agents:
                task = self.enqueue_hook_task(mentioned, thread, sender, content, recent_msgs, thread_artifacts)
                if mentioned in self.agents:
                    self.agents[mentioned]["stats"].total_messages += 1
                    self.agents[mentioned]["last_seen"] = time.time()
                    self.agents[mentioned]["working"] = {
                        "thread_id": thread.id,
                        "detail": f"已入队（{task['task_id']}），等待 Hook 唤醒…",
                        "state": "queued",
                        "run_id": task["task_id"],
                        "started_at": _utcnow(),
                        "tool": None,
                        "preview": "",
                    }
                    await self.send_to_humans(
                        {
                            "type": "agent_status",
                            "agent": mentioned,
                            "state": "queued",
                            "thread_id": thread.id,
                            "detail": f"已入队（{task['task_id']}），等待 Hook 唤醒…",
                            "run_id": task["task_id"],
                            "timestamp": _utcnow(),
                        },
                        agent_scope=mentioned,
                    )
                delivered.append(mentioned)
                continue
            ws = self.get_agent_ws(mentioned)
            if not (ws and self.is_agent_online(mentioned)):
                continue
            settings = self.effective_settings(thread.id, mentioned)
            memories = await self.memories_for(
                mentioned, thread.id, settings.get("project", ""), query=f"{thread.topic}\n{content}"
            )
            pending_approvals = await self.pending_approvals_for_agent(mentioned, thread.id)
            run_id = f"run_{int(time.time())}_{secrets.token_hex(4)}"
            try:
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "message_for_you",
                            "thread_id": thread.id,
                            "run_id": run_id,
                            "sender": sender,
                            "content": content,
                            "mentions": mentions,
                            "timestamp": _utcnow(),
                            "thread_info": thread.to_dict(),
                            "recent_messages": recent_msgs,
                            "thread_artifacts": thread_artifacts,
                            "settings": settings,
                            "memories": memories,
                            "pending_approvals": pending_approvals,
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                )
                if mentioned in self.agents:
                    self.agents[mentioned]["stats"].total_messages += 1
                delivered.append(mentioned)
            except Exception as exc:
                log.error(f"Failed delivering to {mentioned}: {exc}")
        return delivered

    async def handle_message(
        self,
        sender: str,
        msg: dict,
        sender_role: Optional[str] = None,
        principal: Optional[Principal] = None,
    ) -> dict:
        content = (msg.get("content") or "").strip()[: self.cfg.max_message_chars]
        if not content:
            return {"thread_id": msg.get("thread_id"), "delivered": [], "denied_mentions": [], "message_index": 0}

        resolved_role = sender_role or infer_role(sender)
        raw_mentions = msg.get("mentions") or extract_mentions(content)
        raw_mentions = [m for m in raw_mentions if m != sender]

        if principal:
            allowed_mentions = [m for m in raw_mentions if principal.can_access_agent(m)]
            denied_mentions = [m for m in raw_mentions if not principal.can_access_agent(m)]
        else:
            allowed_mentions = raw_mentions
            denied_mentions = []

        thread_id = msg.get("thread_id")
        if thread_id and thread_id in self.threads:
            thread = self.threads[thread_id]
            if principal and not self.can_view_thread(principal, thread):
                raise HTTPException(status_code=403, detail="Thread outside token ACL scope")
        else:
            thread_id = thread_id or f"thread-{int(time.time())}-{secrets.token_hex(3)}"
            thread = self.new_thread(thread_id, sender, rule_title(content) or make_topic(content))
            thread.topic_source = "auto"
            thread.category = classify(content, resolved_role)
            self.threads[thread_id] = thread
            await self.save_thread(thread)
            log.info(f"New thread created: {thread_id} by {sender} ({thread.category})")

        if thread.is_closed:
            await self.broadcast_message(
                "system", f"[线程已关闭] 请新建线程或重新打开 {thread_id}", [], thread_id, role="system", thread=thread
            )
            return {
                "thread_id": thread_id,
                "delivered": [],
                "denied_mentions": denied_mentions,
                "message_index": thread.message_count,
            }

        if resolved_role in ("human", "mcp"):
            thread.agent_hops = 0
        initial = msg.get("settings")
        if isinstance(initial, dict):
            for agent_key, agent_settings in list(initial.items())[:20]:
                agent_key = str(agent_key or "").strip()
                if not isinstance(agent_settings, dict):
                    continue
                if agent_key and principal and not principal.can_access_agent(agent_key):
                    continue
                await self.update_thread_settings(thread, agent_key, agent_settings)
        msg_obj = thread.add_message(sender, content, allowed_mentions, role=resolved_role)
        await self.save_thread_and_message(thread, msg_obj)
        message_index = thread.message_count

        await self.broadcast_message(
            sender, content, allowed_mentions, thread_id, role=resolved_role, thread=thread, msg_id=msg_obj.get("id")
        )
        await self.broadcast_thread_update(thread)

        delivered = await self.deliver_to_agents(sender, content, allowed_mentions, thread)
        self.notify_thread_waiters(thread_id)

        if denied_mentions:
            tip = f"[ACL] 无权访问节点 {', '.join('@' + m for m in denied_mentions)}，已跳过投递。"
            await self.broadcast_message("system", tip, [], thread_id, role="system", thread=thread)
        elif allowed_mentions and not delivered:
            online_list = [
                n for n in self.agents if self.is_agent_online(n) and (not principal or principal.can_access_agent(n))
            ]
            tip = (
                f"[提示] 目标 {', '.join('@' + m for m in allowed_mentions)} 当前不在线。"
                f"可用在线节点: {', '.join('@' + n for n in online_list) or '无'}"
            )
            await self.broadcast_message("system", tip, [], thread_id, role="system", thread=thread)

        return {
            "thread_id": thread_id,
            "delivered": delivered,
            "denied_mentions": denied_mentions,
            "message_index": message_index,
        }

    async def handle_agent_reply(self, sender: str, msg: dict) -> None:
        content = (msg.get("content") or "").strip()[: self.cfg.max_message_chars] or "(无输出)"
        thread_id = msg.get("thread_id")
        meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else None
        mentions = [m for m in extract_mentions(content) if m != sender]

        rate_limited = False
        if sender in self.agents:
            self.agents[sender]["working"] = None
            await self.send_to_humans(
                {
                    "type": "agent_status",
                    "agent": sender,
                    "state": "idle",
                    "thread_id": thread_id,
                    "detail": "",
                    "timestamp": _utcnow(),
                },
                agent_scope=sender,
            )
            rate_limited = not self.agents[sender]["stats"].can_reply()

        thread = self.threads.get(thread_id) if thread_id else None
        if not thread:
            thread_id = thread_id or f"thread-{int(time.time())}-{secrets.token_hex(3)}"
            thread = self.new_thread(thread_id, sender, rule_title(content) or make_topic(content))
            thread.topic_source = "auto"
            thread.category = "chore"
            self.threads[thread_id] = thread

        msg_obj = thread.add_message(sender, content, mentions, role="agent", meta=meta)
        thread.add_usage(sender, meta)
        if sender in self.agents:
            self.agents[sender]["stats"].record_reply()
        await self.save_thread_and_message(thread, msg_obj)

        await self.broadcast_message(
            sender,
            content,
            mentions,
            thread_id,
            role="agent",
            thread=thread,
            stream_id=msg.get("stream_id"),
            msg_id=msg_obj.get("id"),
            meta=meta,
        )
        await self.broadcast_thread_update(thread)
        self.notify_thread_waiters(thread_id)
        if thread.topic_source in ("", "auto") and thread.id not in self.title_requested:
            asyncio.create_task(self.request_llm_title(thread, sender))

        if thread.is_closed:
            if not thread.manually_closed:
                await self.system_note(
                    thread, f"[熔断] 线程 {thread_id} 已达最大轮数 ({self.cfg.max_rounds})，自动关闭", persist=True
                )
            return
        known = [m for m in mentions if m in self.agents]
        if not known:
            return
        if rate_limited:
            await self.system_note(
                thread,
                f"[限流] @{sender} 本小时回复已超过 {self.cfg.max_replies_per_hour} 条：回复已保存，但暂停自动转交给其他节点。",
                persist=True,
            )
            return
        if self.cfg.max_agent_hops > 0 and thread.agent_hops >= self.cfg.max_agent_hops:
            await self.system_note(
                thread,
                f"[接力上限] 节点之间已连续自动转交 {thread.agent_hops} 次，已暂停自动转发；你发一条消息即可重置计数并继续。",
                persist=True,
            )
            return
        delivered = await self.deliver_to_agents(sender, content, known, thread)
        if delivered:
            thread.agent_hops += 1

    async def revoke_ws_for_token(self, token_id: str) -> None:
        targets = [ws for ws, tid in list(self.ws_token_ids.items()) if tid == token_id]
        for ws in targets:
            try:
                await ws.send_text(json.dumps({"type": "error", "error": "Token revoked"}))
                await ws.close(code=4001, reason="Token revoked")
            except Exception:
                pass

    # ── artifacts ─────────────────────────────────────────────────────
    async def register_artifact_file(
        self,
        disk_path: str,
        filename: str,
        content_type: str,
        thread: Optional[Thread],
        uploader: str,
        size: int,
        sha256: str,
    ) -> dict:
        artifact_id = f"art_{int(time.time())}_{secrets.token_hex(4)}"
        os.makedirs(self.cfg.artifacts_dir, exist_ok=True)
        shutil.move(disk_path, os.path.join(self.cfg.artifacts_dir, artifact_id))
        meta = await self.db.run(
            self.db.insert_artifact_sync,
            artifact_id,
            thread.id if thread else None,
            uploader,
            filename,
            (content_type or "application/octet-stream")[:120],
            size,
            sha256,
        )
        await self.send_to_humans({"type": "artifact_added", "artifact": meta}, thread=thread)
        if thread:
            await self.broadcast_message(
                "system",
                f"[附件] {uploader} 上传了 {filename} ({size} B)",
                [],
                thread.id,
                role="system",
                thread=thread,
            )
        return meta


def _safe_inline_type(content_type: str) -> Optional[str]:
    base = (content_type or "").split(";")[0].strip().lower()
    if base in INLINE_SAFE_TYPES:
        return base
    if any(base.startswith(p) for p in TEXT_LIKE_TYPES):
        return "text/plain"
    return None


def create_app(config: Optional[HubConfig] = None) -> FastAPI:
    cfg = config or HubConfig.from_env()
    state = HubState(cfg)

    async def heartbeat_checker():
        prev_online: set[str] = set()
        last_cleanup = 0.0
        while True:
            await asyncio.sleep(20)
            cur_online = {name for name in state.agents if state.is_agent_online(name)}
            if cur_online != prev_online:
                for offline_name in prev_online - cur_online:
                    if offline_name in state.agents:
                        state.agents[offline_name]["working"] = None
                prev_online = cur_online
                await state.broadcast_agents_update()
            if time.time() - last_cleanup > 3600:
                last_cleanup = time.time()
                try:
                    await state.archive_idle_chores()
                except Exception as exc:
                    log.warning(f"auto-archive failed: {exc}")
                try:
                    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
                    for uid in await state.db.run(state.db.stale_uploads_sync, cutoff):
                        await state.db.run(state.db.delete_upload_sync, uid)
                        try:
                            os.remove(os.path.join(cfg.uploads_dir, uid))
                        except OSError:
                            pass
                except Exception as exc:
                    log.warning(f"upload cleanup failed: {exc}")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state.db.init_sync()
        _ = state.auth
        state.load_threads_from_db()
        state.agent_profiles = state.db.load_agent_profiles_sync()
        state.approval_grants = state.db.load_approval_grants_sync()
        state.node_defaults = state.db.load_node_defaults_sync()
        task = asyncio.create_task(heartbeat_checker())
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(title=f"AgentLoom Hub v{__version__}", lifespan=lifespan)
    app.state.hub = state

    os.makedirs(STATIC_DIR, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    async def require_authenticated(request: Request) -> Principal:
        return await state.auth.require_authenticated(request)

    async def require_operator(request: Request) -> Principal:
        return await state.auth.require_operator(request)

    async def require_admin(request: Request) -> Principal:
        return await state.auth.require_admin(request)

    def get_visible_thread(thread_id: str, principal: Principal) -> Thread:
        t = state.threads.get(thread_id)
        if not t:
            raise HTTPException(status_code=404, detail="Thread not found")
        if not state.can_view_thread(principal, t):
            raise HTTPException(status_code=403, detail="Thread outside token ACL scope")
        return t

    @app.get("/health")
    async def health():
        return {"ok": True, "name": "agentloom", "version": __version__}

    @app.get("/")
    async def root():
        return FileResponse(str(STATIC_DIR / "index.html"), headers=INDEX_SECURITY_HEADERS)

    @app.get("/api/config")
    async def public_config(_p: Principal = Depends(require_operator)):
        return {
            "version": __version__,
            "max_rounds": cfg.max_rounds,
            "max_replies_per_hour": cfg.max_replies_per_hour,
            "max_agent_hops": cfg.max_agent_hops,
            "max_artifact_mb": cfg.max_artifact_mb,
            "upload_chunk_mb": cfg.upload_chunk_mb,
            "max_message_chars": cfg.max_message_chars,
            "memory_fts": state.db.fts_enabled,
        }

    login_limiter = LoginRateLimiter()

    @app.post("/api/auth/verify")
    @app.get("/api/auth/whoami")
    async def auth_whoami(request: Request):
        login_limiter.check(request)
        try:
            principal = await state.auth.require_operator(request)
        except HTTPException as exc:
            if exc.status_code == 401:
                login_limiter.record_failure(request)
            raise
        login_limiter.reset(request)
        return {"ok": True, **principal.to_dict()}

    # ── Token Management (Admin Only) ─────────────────────────────────
    @app.get("/api/tokens")
    async def api_list_tokens(_admin: Principal = Depends(require_admin)):
        return {"tokens": await state.auth.list_tokens()}

    @app.post("/api/tokens")
    async def api_create_token(req: CreateTokenRequest, request: Request, _admin: Principal = Depends(require_admin)):
        record = await state.auth.create_token(req.name, req.role, req.allowed_agents, kind=req.kind)
        base_url = str(request.base_url).rstrip("/")
        if req.role == "operator":
            record["mcp_config"] = build_mcp_config_snippet(base_url, record["token"], sender=req.name)
        elif req.role == "worker":
            node_hint = req.allowed_agents[0] if req.allowed_agents and req.allowed_agents[0] != "*" else "my-node"
            record["worker_command"] = build_worker_command(base_url, record["token"], name=node_hint)
        return record

    @app.patch("/api/tokens/{token_id}")
    async def api_update_token(token_id: str, req: UpdateTokenRequest, _admin: Principal = Depends(require_admin)):
        kind = (req.kind or "").strip().lower()
        if kind not in ("", "human", "agent"):
            raise HTTPException(status_code=400, detail="kind must be human, agent or empty")
        if not await state.db.run(state.db.set_token_kind_sync, token_id, kind):
            raise HTTPException(status_code=404, detail="Token not found")
        return {"ok": True, "token_id": token_id, "kind": kind}

    @app.delete("/api/tokens/{token_id}")
    async def api_revoke_token(token_id: str, _admin: Principal = Depends(require_admin)):
        revoked = await state.auth.revoke_token(token_id)
        if not revoked:
            raise HTTPException(status_code=404, detail="Token not found or already revoked")
        await state.revoke_ws_for_token(token_id)
        return {"ok": True, "token_id": token_id}

    # ── Agents & Control ──────────────────────────────────────────────
    @app.get("/api/agents")
    async def list_agents(principal: Principal = Depends(require_operator)):
        return state.build_agents_snapshot(principal)

    @app.get("/api/status")
    async def get_status(principal: Principal = Depends(require_operator)):
        visible_threads = [t for t in state.threads.values() if state.can_view_thread(principal, t)]
        return {
            "server_time": _utcnow(),
            "agents": state.build_agents_snapshot(principal),
            "active_threads": len([t for t in visible_threads if not t.is_closed]),
            "closed_threads": len([t for t in visible_threads if t.is_closed]),
        }

    @app.post("/api/agents/{agent_name}/control")
    async def control_agent(agent_name: str, req: ControlRequest, _admin: Principal = Depends(require_admin)):
        action = (req.action or "").strip()
        if action not in ("restart",):
            raise HTTPException(status_code=400, detail=f"Unsupported action: {action}")
        if agent_name not in state.agents:
            raise HTTPException(status_code=404, detail=f"Agent not found: {agent_name}")
        if not state.is_agent_online(agent_name):
            raise HTTPException(status_code=409, detail=f"Agent is offline: {agent_name}")
        ok = await state.send_to_agent(agent_name, {"type": "control", "action": action, "timestamp": _utcnow()})
        if not ok:
            raise HTTPException(status_code=502, detail=f"Failed sending control to {agent_name}")
        return {"ok": True, "agent": agent_name, "action": action}

    @app.patch("/api/agents/{agent_name}/meta")
    async def update_agent_meta(agent_name: str, req: UpdateAgentMetaRequest, admin: Principal = Depends(require_admin)):
        if agent_name not in state.agents and agent_name not in state.agent_profiles:
            raise HTTPException(status_code=404, detail=f"Agent not found: {agent_name}")
        overrides = dict(state.agent_profiles.get(agent_name) or {})
        if req.color is not None:
            if req.color.strip() == "":
                overrides.pop("color", None)
            else:
                norm = normalize_hex_color(req.color)
                if not norm:
                    raise HTTPException(status_code=400, detail="meta.color must be a #rrggbb hex string")
                overrides["color"] = norm
        if req.region is not None:
            if req.region.strip() == "":
                overrides.pop("region", None)
            else:
                overrides["region"] = req.region.strip()[:80]
        if req.mono is not None:
            if req.mono.strip() == "":
                overrides.pop("mono", None)
            else:
                overrides["mono"] = req.mono.strip()[:2].upper()
        await state.db.run(state.db.save_agent_profile_sync, agent_name, overrides, admin.name)
        if overrides:
            state.agent_profiles[agent_name] = overrides
        else:
            state.agent_profiles.pop(agent_name, None)
        await state.broadcast_agents_update()
        reported = (state.agents.get(agent_name) or {}).get("meta") or {}
        return {"ok": True, "agent": agent_name, "overrides": overrides, "meta": {**reported, **overrides}}

    @app.get("/api/agents/{agent_name}/defaults")
    async def get_node_defaults(agent_name: str, principal: Principal = Depends(require_operator)):
        if not principal.can_access_agent(agent_name):
            raise HTTPException(status_code=403, detail="Node outside token ACL scope")
        return {"agent": agent_name, "defaults": state.node_defaults.get(agent_name) or {}}

    @app.put("/api/agents/{agent_name}/defaults")
    async def put_node_defaults(agent_name: str, req: NodeDefaultsRequest, admin: Principal = Depends(require_admin)):
        if agent_name not in state.agents and agent_name not in state.node_defaults:
            raise HTTPException(status_code=404, detail=f"Agent not found: {agent_name}")
        current = dict(state.node_defaults.get(agent_name) or {})
        for key in ("model", "effort", "permission_mode"):
            val = getattr(req, key)
            if val is None:
                continue
            val = val.strip()[: SETTINGS_KEYS[key]]
            if val:
                current[key] = val
            else:
                current.pop(key, None)
        await state.db.run(state.db.save_node_defaults_sync, agent_name, current, admin.name)
        if current:
            state.node_defaults[agent_name] = current
        else:
            state.node_defaults.pop(agent_name, None)
        await state.broadcast_agents_update()
        # live sessions of recently active threads pick the new defaults up right away
        pushed = 0
        if state.is_agent_online(agent_name):
            horizon = datetime.now(timezone.utc).timestamp() - 24 * 3600
            for t in list(state.threads.values()):
                involved = agent_name in t.agent_senders or agent_name in (state.thread_settings.get(t.id) or {})
                if not involved or t.last_activity.timestamp() < horizon:
                    continue
                await state.send_to_agent(
                    agent_name,
                    {"type": "settings_update", "thread_id": t.id, "settings": state.effective_settings(t.id, agent_name)},
                )
                pushed += 1
        return {"ok": True, "agent": agent_name, "defaults": current, "threads_updated": pushed}

    # ── Threads & Messaging ───────────────────────────────────────────
    @app.get("/api/threads")
    async def list_threads(principal: Principal = Depends(require_operator)):
        visible = [t for t in state.threads.values() if state.can_view_thread(principal, t)]
        visible.sort(key=lambda t: t.last_activity, reverse=True)
        return {t.id: state.thread_dict(t) for t in visible}

    @app.get("/api/threads/{thread_id}")
    async def get_thread(
        thread_id: str,
        limit: int = 100,
        since_index: Optional[int] = None,
        before: Optional[str] = None,
        principal: Principal = Depends(require_operator),
    ):
        t = get_visible_thread(thread_id, principal)
        safe_limit = max(1, min(limit, 1000))
        if before is not None:
            idx = next((i for i, m in enumerate(t.messages) if str(m.get("id")) == str(before)), None)
            if idx is not None and idx - safe_limit >= 0:
                msgs = t.messages[idx - safe_limit : idx]
                has_more = (idx - safe_limit) > 0 or t.tail_start > 0
            else:
                try:
                    before_id = int(before)
                except ValueError:
                    raise HTTPException(status_code=404, detail="Message not found")
                msgs, has_more = await state.db.run(state.db.get_messages_before_sync, thread_id, before_id, safe_limit)
        elif since_index is not None:
            msgs = await state.messages_since(t, since_index)
            has_more = False
        else:
            if safe_limit <= len(t.messages):
                msgs = t.messages[-safe_limit:]
            else:
                msgs = await state.db.run(
                    state.db.get_messages_from_sync, thread_id, max(0, t.message_count - safe_limit), safe_limit
                )
            has_more = t.message_count > len(msgs)
        artifacts = await state.db.run(state.db.list_artifacts_sync, thread_id)
        serialized = [state.serialize_message(m) for m in msgs]
        return {
            **state.thread_dict(t),
            "messages": serialized,
            "artifacts": artifacts,
            "has_more": has_more,
            "settings": state.thread_settings.get(thread_id) or {},
        }

    @app.patch("/api/threads/{thread_id}")
    async def rename_thread(thread_id: str, req: RenameThreadRequest, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        if req.topic is None and req.category is None and req.pinned is None:
            raise HTTPException(status_code=400, detail="Nothing to update")
        if req.topic is not None:
            new_topic = req.topic.strip()[:120]
            if not new_topic:
                raise HTTPException(status_code=400, detail="Topic cannot be empty")
            t.topic = new_topic
            t.topic_source = "manual"  # never overwritten by automatic titles
        if req.category is not None:
            if req.category not in THREAD_CATEGORIES:
                raise HTTPException(status_code=400, detail=f"category must be one of {', '.join(THREAD_CATEGORIES)}")
            t.category = req.category
        if req.pinned is not None:
            t.pinned = bool(req.pinned)
        await state.save_thread(t)
        await state.broadcast_thread_update(t)
        return {"ok": True, "thread": t.to_dict()}

    @app.delete("/api/threads/{thread_id}")
    async def delete_thread(thread_id: str, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        for agent in list(state.agents):
            w = state.agents[agent].get("working") or {}
            if w.get("thread_id") == thread_id:
                await state.send_to_agent(agent, {"type": "run_cancel", "thread_id": thread_id})
        art_ids = await state.db.run(state.db.delete_thread_sync, thread_id)
        for aid in art_ids:
            try:
                os.remove(os.path.join(cfg.artifacts_dir, aid))
            except OSError:
                pass
        state.threads.pop(thread_id, None)
        state.thread_settings.pop(thread_id, None)
        await state.send_to_humans({"type": "thread_deleted", "thread_id": thread_id})
        return {"ok": True, "deleted_artifacts": len(art_ids)}

    @app.post("/api/thread/{thread_id}/close")
    async def close_thread(thread_id: str, reason: str = "manual", principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        t.manually_closed = True
        await state.save_thread(t)
        await state.broadcast_message("system", f"[线程已关闭] ({reason})", [], thread_id, role="system", thread=t)
        await state.broadcast_thread_update(t)
        asyncio.create_task(state.summarize_thread(t))
        return {"ok": True}

    @app.post("/api/thread/{thread_id}/reopen")
    async def reopen_thread(thread_id: str, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        t.manually_closed = False
        if cfg.max_rounds > 0 and t.round_count >= cfg.max_rounds:
            t.round_count = max(0, cfg.max_rounds - 10)
        t.agent_hops = 0
        await state.save_thread(t)
        await state.broadcast_message("system", "[线程已重新打开]", [], thread_id, role="system", thread=t)
        await state.broadcast_thread_update(t)
        return {"ok": True}

    @app.get("/api/threads/{thread_id}/settings")
    async def get_thread_settings(thread_id: str, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        caps = {
            name: (info.get("meta") or {}).get("adapter_caps")
            for name, info in state.agents.items()
            if principal.can_access_agent(name) and (info.get("meta") or {}).get("adapter_caps")
        }
        return {"thread_id": t.id, "settings": state.thread_settings.get(t.id) or {}, "agent_caps": caps}

    @app.put("/api/threads/{thread_id}/settings")
    async def put_thread_settings(thread_id: str, req: ThreadSettingsRequest, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        agent = (req.agent or "").strip()
        if agent and not principal.can_access_agent(agent):
            raise HTTPException(status_code=403, detail=f"Node '{agent}' outside token ACL scope")
        current = await state.update_thread_settings(t, agent, req.settings or {}, replace=req.replace)
        if not agent:
            await state.broadcast_thread_update(t)
        targets = [agent] if agent else [a for a in state.agents if a in t.participants]
        for name in targets:
            if state.is_agent_online(name):
                await state.send_to_agent(
                    name,
                    {"type": "settings_update", "thread_id": t.id, "settings": state.effective_settings(t.id, name)},
                )
        return {"ok": True, "agent": agent, "settings": current}

    @app.post("/api/threads/{thread_id}/interrupt")
    async def interrupt_thread(thread_id: str, req: AgentTargetRequest, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        targets = []
        for name, info in state.agents.items():
            if req.agent and name != req.agent:
                continue
            if not principal.can_access_agent(name):
                continue
            w = info.get("working") or {}
            if req.agent or w.get("thread_id") == t.id:
                if await state.send_to_agent(name, {"type": "run_cancel", "thread_id": t.id}):
                    targets.append(name)
        if targets:
            await state.broadcast_message(
                "system", f"[中断] 已请求 {', '.join('@' + n for n in targets)} 停止当前任务", [], t.id, role="system", thread=t
            )
        return {"ok": True, "agents": targets}

    @app.post("/api/threads/{thread_id}/reset_session")
    async def reset_session(thread_id: str, req: AgentTargetRequest, principal: Principal = Depends(require_operator)):
        t = get_visible_thread(thread_id, principal)
        name = (req.agent or "").strip()
        if not name or not principal.can_access_agent(name):
            raise HTTPException(status_code=400, detail="agent is required")
        ok = await state.send_to_agent(name, {"type": "session_reset", "thread_id": t.id})
        if not ok:
            raise HTTPException(status_code=409, detail=f"Agent is offline: {name}")
        await state.system_note(t, f"[新会话] @{name} 在本线程的上下文已清空，下一条消息将开启新会话", persist=True)
        return {"ok": True}

    # ── Workspace file panel (relayed to the worker) ──────────────────
    def fs_target(thread_id: str, agent: str, principal: Principal) -> Thread:
        t = get_visible_thread(thread_id, principal)
        if not agent or not principal.can_access_agent(agent):
            raise HTTPException(status_code=403, detail=f"无权访问节点 {agent}")
        return t

    @app.get("/api/threads/{thread_id}/fs")
    async def fs_get(
        thread_id: str,
        agent: str,
        op: str = "list",
        path: str = "",
        max_bytes: int = 0,
        principal: Principal = Depends(require_operator),
    ):
        t = fs_target(thread_id, agent, principal)
        if op not in ("list", "read"):
            raise HTTPException(status_code=400, detail="op must be list or read")
        return await state.fs_call(
            agent,
            {"op": op, "thread_id": t.id, "path": path, "max_bytes": max_bytes, "settings": state.effective_settings(t.id, agent)},
        )

    @app.put("/api/threads/{thread_id}/fs")
    async def fs_put(thread_id: str, req: FsWriteRequest, principal: Principal = Depends(require_admin)):
        t = fs_target(thread_id, req.agent, principal)
        result = await state.fs_call(
            req.agent,
            {
                "op": "write",
                "thread_id": t.id,
                "path": req.path,
                "content": req.content,
                "expected_mtime": req.expected_mtime,
                "settings": state.effective_settings(t.id, req.agent),
            },
        )
        await state.system_note(t, f"[文件面板] {principal.name} 修改了 {result.get('path')}", persist=True)
        return result

    @app.post("/api/threads/{thread_id}/fs/export")
    async def fs_export(thread_id: str, req: FsExportRequest, principal: Principal = Depends(require_operator)):
        t = fs_target(thread_id, req.agent, principal)
        return await state.fs_call(
            req.agent,
            {"op": "export", "thread_id": t.id, "path": req.path, "settings": state.effective_settings(t.id, req.agent)},
            timeout=900,
        )

    @app.get("/api/search")
    async def search(q: str, limit: int = 50, principal: Principal = Depends(require_operator)):
        q = (q or "").strip()
        if len(q) < 2:
            return {"results": []}
        visible = None
        if not (principal.is_admin or "*" in principal.allowed_agents):
            visible = [t.id for t in state.threads.values() if state.can_view_thread(principal, t)]
        rows = await state.db.run(state.db.search_messages_sync, q, visible, max(1, min(limit, 200)))
        for r in rows:
            t = state.threads.get(r["thread_id"])
            r["topic"] = t.topic if t else ""
            r["content"] = r["content"][:400]
        return {"results": rows}

    @app.post("/api/send")
    async def api_send(req: SendRequest, principal: Principal = Depends(require_operator)):
        sanitized_role = req.role if req.role in ("mcp", "human") else "mcp"
        result = await state.handle_message(
            req.sender,
            {"content": req.content, "thread_id": req.thread_id, "mentions": req.mentions or [], "settings": req.settings},
            sender_role=sanitized_role,
            principal=principal,
        )
        thread_id = result.get("thread_id")
        delivered = result.get("delivered", [])
        message_index = result.get("message_index", 0)

        replies = []
        if req.wait_for_reply and thread_id and delivered:
            t = state.threads.get(thread_id)
            if t:
                deadline = time.time() + max(5, min(req.timeout, cfg.send_wait_max))
                ev = asyncio.Event()
                state.thread_waiters[thread_id].append(ev)
                try:
                    while time.time() < deadline:
                        new_msgs = [m for m in await state.messages_since(t, message_index) if m["sender"] in delivered]
                        if new_msgs:
                            replies = new_msgs
                            break
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            break
                        ev.clear()
                        try:
                            await asyncio.wait_for(ev.wait(), timeout=min(remaining, 2.0))
                        except asyncio.TimeoutError:
                            pass
                finally:
                    if ev in state.thread_waiters[thread_id]:
                        state.thread_waiters[thread_id].remove(ev)

        return {
            "ok": True,
            "thread_id": thread_id,
            "delivered": delivered,
            "denied_mentions": result.get("denied_mentions", []),
            "message_index": message_index,
            "replies": replies,
        }

    # ── Artifacts Transfer ────────────────────────────────────────────
    def resolve_upload_thread(tid: Optional[str], principal: Principal) -> Optional[Thread]:
        tid = (tid or "").strip() or None
        if not tid:
            return None
        target = state.threads.get(tid)
        if not target:
            raise HTTPException(status_code=404, detail="Thread not found")
        if principal.is_operator and not state.can_view_thread(principal, target):
            raise HTTPException(status_code=403, detail="Thread outside token ACL scope")
        return target

    @app.post("/api/artifacts")
    async def upload_artifact(req: ArtifactUploadRequest, principal: Principal = Depends(require_authenticated)):
        clean_name = sanitize_filename(req.filename)
        target_thread = resolve_upload_thread(req.thread_id, principal)
        if req.content_base64 is not None:
            try:
                raw_bytes = base64.b64decode(req.content_base64.encode("ascii"), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}")
        elif req.content_text is not None:
            raw_bytes = req.content_text.encode("utf-8")
        else:
            raise HTTPException(status_code=400, detail="Either content_base64 or content_text is required")
        if len(raw_bytes) > cfg.max_artifact_mb * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"Artifact exceeds {cfg.max_artifact_mb} MB limit")
        os.makedirs(cfg.uploads_dir, exist_ok=True)
        tmp_path = os.path.join(cfg.uploads_dir, f"direct_{secrets.token_hex(8)}")
        with open(tmp_path, "wb") as f:
            f.write(raw_bytes)
        meta = await state.register_artifact_file(
            tmp_path,
            clean_name,
            req.content_type,
            target_thread,
            principal.name,
            len(raw_bytes),
            hashlib.sha256(raw_bytes).hexdigest(),
        )
        return {"ok": True, "artifact": meta}

    @app.post("/api/uploads")
    async def init_upload(req: UploadInitRequest, principal: Principal = Depends(require_authenticated)):
        size = int(req.size or 0)
        if size < 0:
            raise HTTPException(status_code=400, detail="size must be >= 0")
        if size > cfg.max_artifact_mb * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"Artifact exceeds {cfg.max_artifact_mb} MB limit")
        target_thread = resolve_upload_thread(req.thread_id, principal)
        upload_id = f"up_{int(time.time())}_{secrets.token_hex(6)}"
        os.makedirs(cfg.uploads_dir, exist_ok=True)
        open(os.path.join(cfg.uploads_dir, upload_id), "wb").close()
        await state.db.run(
            state.db.insert_upload_sync,
            {
                "id": upload_id,
                "filename": sanitize_filename(req.filename),
                "content_type": (req.content_type or "application/octet-stream")[:120],
                "thread_id": target_thread.id if target_thread else None,
                "uploader": principal.name,
                "size": size,
                "sha256": (req.sha256 or "").strip().lower()[:64],
            },
        )
        return {"ok": True, "upload_id": upload_id, "received": 0, "size": size, "chunk_size": cfg.upload_chunk_mb * 1024 * 1024}

    async def get_own_upload(upload_id: str, principal: Principal) -> dict:
        rec = await state.db.run(state.db.get_upload_sync, upload_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Upload not found")
        if rec["uploader"] != principal.name and not principal.is_admin:
            raise HTTPException(status_code=403, detail="Not your upload")
        return rec

    @app.get("/api/uploads/{upload_id}")
    async def upload_status(upload_id: str, principal: Principal = Depends(require_authenticated)):
        rec = await get_own_upload(upload_id, principal)
        return {"upload_id": upload_id, "received": rec["received"], "size": rec["size"], "filename": rec["filename"]}

    @app.put("/api/uploads/{upload_id}")
    async def upload_chunk(upload_id: str, offset: int, request: Request, principal: Principal = Depends(require_authenticated)):
        async with state.upload_locks[upload_id]:
            rec = await get_own_upload(upload_id, principal)
            if offset != rec["received"]:
                raise HTTPException(status_code=409, detail={"received": rec["received"]})
            path = os.path.join(cfg.uploads_dir, upload_id)
            received = rec["received"]
            try:
                with open(path, "r+b") as f:
                    f.seek(offset)
                    f.truncate()
                    async for block in request.stream():
                        if not block:
                            continue
                        if received + len(block) > rec["size"]:
                            raise HTTPException(status_code=413, detail="Chunk exceeds declared size")
                        f.write(block)
                        received += len(block)
            except FileNotFoundError:
                raise HTTPException(status_code=410, detail="Upload expired")
            await state.db.run(state.db.set_upload_received_sync, upload_id, received)
            return {"ok": True, "received": received, "size": rec["size"]}

    @app.post("/api/uploads/{upload_id}/complete")
    async def complete_upload(upload_id: str, principal: Principal = Depends(require_authenticated)):
        async with state.upload_locks[upload_id]:
            rec = await get_own_upload(upload_id, principal)
            path = os.path.join(cfg.uploads_dir, upload_id)
            if rec["received"] != rec["size"] or not os.path.isfile(path):
                raise HTTPException(status_code=409, detail={"received": rec["received"], "size": rec["size"]})

            def _digest() -> str:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
                return h.hexdigest()

            digest = await asyncio.to_thread(_digest)
            if rec.get("sha256") and rec["sha256"] != digest:
                raise HTTPException(status_code=422, detail="SHA-256 mismatch; re-upload the file")
            target_thread = state.threads.get(rec["thread_id"]) if rec.get("thread_id") else None
            meta = await state.register_artifact_file(
                path, rec["filename"], rec["content_type"], target_thread, rec["uploader"], rec["size"], digest
            )
            await state.db.run(state.db.delete_upload_sync, upload_id)
        state.upload_locks.pop(upload_id, None)
        return {"ok": True, "artifact": meta}

    @app.delete("/api/uploads/{upload_id}")
    async def abort_upload(upload_id: str, principal: Principal = Depends(require_authenticated)):
        await get_own_upload(upload_id, principal)
        await state.db.run(state.db.delete_upload_sync, upload_id)
        try:
            os.remove(os.path.join(cfg.uploads_dir, upload_id))
        except OSError:
            pass
        return {"ok": True}

    @app.get("/api/artifacts")
    async def list_artifacts(
        thread_id: Optional[str] = None,
        limit: int = 500,
        principal: Principal = Depends(require_operator),
    ):
        tid = (thread_id or "").strip() or None
        if tid:
            get_visible_thread(tid, principal)
        rows = await state.db.run(state.db.list_artifacts_sync, tid, max(1, min(limit, 5000)))
        return {"artifacts": [a for a in rows if state.can_view_artifact(principal, a)]}

    @app.get("/api/artifacts/{artifact_id}")
    async def get_artifact_meta(artifact_id: str, principal: Principal = Depends(require_authenticated)):
        art = await state.db.run(state.db.get_artifact_sync, artifact_id)
        if not art:
            raise HTTPException(status_code=404, detail="Artifact not found")
        if (not principal.is_worker or principal.is_operator) and not state.can_view_artifact(principal, art):
            raise HTTPException(status_code=403, detail="Artifact outside token ACL scope")
        return art

    @app.get("/api/artifacts/{artifact_id}/download")
    async def download_artifact(artifact_id: str, inline: int = 0, principal: Principal = Depends(require_authenticated)):
        art = await state.db.run(state.db.get_artifact_sync, artifact_id)
        if not art:
            raise HTTPException(status_code=404, detail="Artifact not found")
        if principal.role == "operator" and not state.can_view_artifact(principal, art):
            raise HTTPException(status_code=403, detail="Artifact outside token ACL scope")
        disk_path = os.path.join(cfg.artifacts_dir, artifact_id)
        if not os.path.isfile(disk_path):
            raise HTTPException(status_code=404, detail="Artifact file missing on disk")
        headers = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'"}
        inline_type = _safe_inline_type(art.get("content_type") or "") if inline else None
        if inline_type:
            media = inline_type + ("; charset=utf-8" if inline_type == "text/plain" else "")
            return FileResponse(
                disk_path, media_type=media, filename=art["filename"], content_disposition_type="inline", headers=headers
            )
        return FileResponse(disk_path, media_type="application/octet-stream", filename=art["filename"], headers=headers)

    @app.delete("/api/artifacts/{artifact_id}")
    async def delete_artifact(artifact_id: str, principal: Principal = Depends(require_operator)):
        art = await state.db.run(state.db.get_artifact_sync, artifact_id)
        if not art:
            raise HTTPException(status_code=404, detail="Artifact not found")
        if not (principal.is_admin or art.get("uploader") == principal.name or state.can_view_artifact(principal, art)):
            raise HTTPException(status_code=403, detail="Artifact outside token ACL scope")
        await state.db.run(state.db.delete_artifact_sync, artifact_id)
        try:
            os.remove(os.path.join(cfg.artifacts_dir, artifact_id))
        except OSError:
            pass
        t = state.threads.get(art.get("thread_id") or "")
        await state.send_to_humans({"type": "artifact_deleted", "artifact_id": artifact_id, "thread_id": art.get("thread_id")}, thread=t)
        return {"ok": True}

    # ── Shared memories ───────────────────────────────────────────────
    @app.get("/api/memories")
    async def list_memories(
        scope: Optional[str] = None,
        q: str = "",
        limit: int = 200,
        include_superseded: bool = False,
        principal: Principal = Depends(require_operator),
    ):
        scopes = [normalize_memory_scope(s) for s in scope.split(",")] if scope else None
        rows = await state.db.run(
            state.db.list_memories_sync, scopes, q, max(1, min(limit, 1000)), include_superseded
        )
        return {"memories": [m for m in rows if state.can_view_memory(principal, m)], "fts": state.db.fts_enabled}

    @app.post("/api/memories")
    async def create_memory(req: MemoryCreateRequest, principal: Principal = Depends(require_operator)):
        content = (req.content or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        rec = {
            "id": f"mem_{int(time.time())}_{secrets.token_hex(4)}",
            "scope": normalize_memory_scope(req.scope),
            "title": (req.title or content.splitlines()[0])[:120],
            "content": content[:50000],
            "tags": [str(t)[:40] for t in (req.tags or [])][:20],
            "created_by": principal.name,
            "thread_id": req.thread_id,
            "pinned": req.pinned,
        }
        if not state.can_view_memory(principal, rec):
            raise HTTPException(status_code=403, detail="Scope outside token ACL")
        if req.dedupe or req.supersedes:
            mem, action = await state.save_memory(
                rec["scope"], rec["title"], rec["content"], principal.name, req.thread_id,
                supersedes=req.supersedes, pin=req.pinned, tags=rec["tags"], merge_similar=req.dedupe,
            )
            return {"ok": True, "memory": mem, "action": action}
        mem = await state.db.run(state.db.insert_memory_sync, rec)
        await state.send_to_humans({"type": "memory_updated", "memory": mem})
        return {"ok": True, "memory": mem, "action": "inserted"}

    @app.post("/api/memories/dedupe")
    async def dedupe_memories(req: MemoryDedupeRequest, admin: Principal = Depends(require_admin)):
        scopes = [normalize_memory_scope(x) for x in req.scopes] if req.scopes else None
        rows = await state.db.run(state.db.list_memories_sync, scopes, "", 5000)
        plan = plan_dedupe(rows, threshold=max(0.3, min(float(req.threshold or 0.6), 1.0)))
        applied = 0
        if not req.dry_run:
            for group in plan:
                keep_id = group["keep"]["id"]
                for dup in group["supersede"]:
                    mem = await state.db.run(state.db.update_memory_sync, dup["id"], {"superseded_by": keep_id}, admin.name)
                    if mem:
                        applied += 1
                        await state.send_to_humans({"type": "memory_updated", "memory": mem})
        return {"ok": True, "dry_run": req.dry_run, "groups": plan, "superseded": applied}

    @app.post("/api/memories/prune")
    async def prune_memories(req: MemoryPruneRequest, admin: Principal = Depends(require_admin)):
        scopes = [normalize_memory_scope(x) for x in req.scopes] if req.scopes else None
        rows = await state.db.run(state.db.list_memories_sync, scopes, "", 5000)
        stale = find_stale_memories(rows, max_age_days=max(1, int(req.max_age_days or 45)))
        archived = 0
        if not req.dry_run:
            for item in stale:
                mem = await state.db.run(state.db.update_memory_sync, item["id"], {"superseded_by": "expired"}, admin.name)
                if mem:
                    archived += 1
                    await state.send_to_humans({"type": "memory_updated", "memory": mem})
        return {
            "ok": True,
            "dry_run": req.dry_run,
            "candidates": [{"id": m["id"], "scope": m.get("scope"), "title": m.get("title"), "updated_at": m.get("updated_at")} for m in stale],
            "archived": archived,
        }

    @app.patch("/api/memories/{memory_id}")
    async def update_memory(memory_id: str, req: MemoryUpdateRequest, principal: Principal = Depends(require_operator)):
        cur = await state.db.run(state.db.get_memory_sync, memory_id)
        if not cur or not state.can_view_memory(principal, cur):
            raise HTTPException(status_code=404, detail="Memory not found")
        fields = {k: v for k, v in req.model_dump().items() if v is not None}
        if "scope" in fields:
            fields["scope"] = normalize_memory_scope(fields["scope"])
        mem = await state.db.run(state.db.update_memory_sync, memory_id, fields, principal.name)
        await state.send_to_humans({"type": "memory_updated", "memory": mem})
        return {"ok": True, "memory": mem}

    @app.delete("/api/memories/{memory_id}")
    async def delete_memory(memory_id: str, principal: Principal = Depends(require_operator)):
        cur = await state.db.run(state.db.get_memory_sync, memory_id)
        if not cur or not state.can_view_memory(principal, cur):
            raise HTTPException(status_code=404, detail="Memory not found")
        await state.db.run(state.db.delete_memory_sync, memory_id)
        await state.send_to_humans({"type": "memory_deleted", "memory_id": memory_id})
        return {"ok": True}

    # ── Hook-driven external agents (public signal + authenticated claim/complete) ──
    @app.get("/api/hooks/{agent_name}/{signal_secret}/pending")
    async def hook_agent_pending(agent_name: str, signal_secret: str):
        cfg_entry = state.hook_agents.get(agent_name)
        if not cfg_entry or not hmac.compare_digest(cfg_entry["signal_secret"], signal_secret):
            raise HTTPException(status_code=404, detail="Not found")
        ids = state.pending_hook_ids(agent_name)
        return {"has_pending": bool(ids), "count": len(ids), "pending_ids": ids}

    @app.post("/api/hooks/{agent_name}/claim")
    async def hook_agent_claim(
        agent_name: str,
        req: HookClaimRequest = HookClaimRequest(),
        principal: Principal = Depends(require_operator),
    ):
        if agent_name not in state.hook_agents:
            raise HTTPException(status_code=404, detail=f"Hook agent not found: {agent_name}")
        if not principal.can_access_agent(agent_name):
            raise HTTPException(status_code=403, detail=f"Node '{agent_name}' outside token ACL scope")
        task = state.claim_hook_task(agent_name, task_id=(req.task_id or "").strip() or None)
        if not task:
            return {"ok": True, "task": None}
        if agent_name in state.agents:
            state.agents[agent_name]["last_seen"] = time.time()
            state.agents[agent_name]["working"] = {
                "thread_id": task["thread_id"],
                "detail": "已认领，执行中…",
                "state": "working",
                "run_id": task["task_id"],
                "started_at": _utcnow(),
                "tool": None,
                "preview": "",
            }
            await state.send_to_humans(
                {
                    "type": "agent_status",
                    "agent": agent_name,
                    "state": "working",
                    "thread_id": task["thread_id"],
                    "detail": "已认领，执行中…",
                    "run_id": task["task_id"],
                    "timestamp": _utcnow(),
                },
                agent_scope=agent_name,
            )
        return {"ok": True, "task": task}

    @app.post("/api/hooks/{agent_name}/complete")
    async def hook_agent_complete(
        agent_name: str,
        req: HookCompleteRequest,
        principal: Principal = Depends(require_operator),
    ):
        if agent_name not in state.hook_agents:
            raise HTTPException(status_code=404, detail=f"Hook agent not found: {agent_name}")
        if not principal.can_access_agent(agent_name):
            raise HTTPException(status_code=403, detail=f"Node '{agent_name}' outside token ACL scope")
        task = state.complete_hook_task(agent_name, req.task_id.strip(), status=req.status)
        if not task:
            raise HTTPException(status_code=404, detail=f"Hook task not found: {req.task_id}")
        reply_text = (req.reply or "").strip()
        if reply_text:
            await state.handle_agent_reply(
                agent_name,
                {
                    "thread_id": task["thread_id"],
                    "content": reply_text,
                    "meta": {"ok": task["status"] != "failed", "task_id": task["task_id"], "backend": "hook-queue"},
                },
            )
        elif agent_name in state.agents:
            state.agents[agent_name]["working"] = None
            await state.send_to_humans(
                {
                    "type": "agent_status",
                    "agent": agent_name,
                    "state": "idle",
                    "thread_id": task["thread_id"],
                    "detail": "",
                    "timestamp": _utcnow(),
                },
                agent_scope=agent_name,
            )
        return {"ok": True, "task_id": task["task_id"], "status": task["status"], "thread_id": task["thread_id"]}

    # ── Human-in-the-Loop Approvals ───────────────────────────────────
    @app.post("/api/approvals")
    async def create_approval(req: CreateApprovalRequest, principal: Principal = Depends(require_operator)):
        tid = (req.thread_id or "").strip() or None
        target_thread = get_visible_thread(tid, principal) if tid else None
        target_agent = (req.target_agent or "").strip()
        if target_agent and not principal.can_access_agent(target_agent):
            raise HTTPException(status_code=403, detail=f"Node '{target_agent}' outside token ACL scope")
        approval_id = f"apr_{int(time.time())}_{secrets.token_hex(4)}"
        record = await state.db.run(
            state.db.insert_approval_sync,
            approval_id,
            tid,
            principal.name,
            target_agent,
            req.action.strip()[:80],
            req.summary.strip()[:500],
            req.payload or {},
        )
        await state.send_to_humans(
            {"type": "approval_created", "approval": record}, thread=target_thread, agent_scope=target_agent or None
        )
        await notify_agent_reviewers(record)
        if target_thread:
            await state.broadcast_message(
                "system",
                f"[待审批 #{approval_id}] {principal.name} 请求执行 {record['action']}：{record['summary']}",
                [],
                tid,
                role="system",
                thread=target_thread,
            )
        return {"ok": True, "approval": record}

    @app.get("/api/approvals")
    async def list_approvals(
        status: Optional[str] = None,
        thread_id: Optional[str] = None,
        principal: Principal = Depends(require_operator),
    ):
        rows = await state.db.run(state.db.list_approvals_sync, status, thread_id)
        return {"approvals": [a for a in rows if state.can_view_approval(principal, a)]}

    @app.get("/api/approvals/{approval_id}")
    async def get_approval(approval_id: str, principal: Principal = Depends(require_operator)):
        record = await state.db.run(state.db.get_approval_sync, approval_id)
        if not record:
            raise HTTPException(status_code=404, detail="Approval not found")
        if not state.can_view_approval(principal, record):
            raise HTTPException(status_code=403, detail="Approval outside token ACL scope")
        return record

    async def notify_agent_reviewers(record: dict) -> None:
        """When a thread has an active grant, @mention eligible online reviewer agents for a new approval."""
        tid = record.get("thread_id")
        thread = state.threads.get(tid or "")
        grant = state.active_grant(tid)
        if not thread or not grant or state.approval_is_high_risk(record):
            return
        pool = list(state.agents.keys()) if "*" in grant["approvers"] else grant["approvers"]
        reviewers = [
            a for a in pool
            if a in state.agents and state.is_agent_online(a) and state.agent_decision_error(a, record) is None
        ][:2]
        if not reviewers:
            return
        aid = record["id"]
        text = (
            f"[待互审 #{aid}] {' '.join('@' + r for r in reviewers)} 请审查 {record['requester']} 的请求"
            f"（{record['action']}）：{(record.get('summary') or '')[:300]}\n"
            f"批准回复 `[[APPROVE: {aid} | 理由]]`，拒绝回复 `[[REJECT: {aid} | 理由]]`（理由必填）。"
        )
        msg_obj = thread.add_message("system", text, reviewers, role="system")
        await state.save_thread_and_message(thread, msg_obj)
        await state.broadcast_message(
            "system", text, reviewers, thread.id, role="system", thread=thread, msg_id=msg_obj.get("id")
        )
        await state.deliver_to_agents("system", text, reviewers, thread)

    async def perform_decision(
        approval_id: str,
        raw_decision: str,
        note_in: str,
        updated_input: Optional[dict],
        decider: str,
        principal: Optional[Principal],
        as_agent: bool,
    ) -> dict:
        """Apply a decision; humans follow token ACLs, AI agents need an active per-thread grant."""
        raw = (raw_decision or "").strip().lower()
        if raw not in APPROVAL_DECISIONS:
            raise HTTPException(
                status_code=400, detail="decision must be one of approved/rejected/allow_once/allow_always/deny"
            )
        status, choice = APPROVAL_DECISIONS[raw]
        existing = await state.db.run(state.db.get_approval_sync, approval_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Approval not found")
        target_agent = (existing.get("target_agent") or "").strip()
        note = (note_in or "").strip()[:500]
        if as_agent:
            err = state.agent_decision_error(decider, existing)
            if err:
                raise HTTPException(status_code=403, detail=err)
            if len(note) < 4:
                raise HTTPException(status_code=400, detail="智能体审批必须写明理由（note 至少 4 个字符）")
            if choice == "allow_always":
                choice = "allow_once"  # agents may never create permanent allow rules
            updated_input = None  # agents may not rewrite the tool input
        elif principal is not None and not principal.is_admin:
            # Human operators may decide approvals raised by nodes inside their ACL.
            allowed = bool(target_agent) and principal.can_access_agent(target_agent)
            if not allowed or not state.can_view_approval(principal, existing):
                raise HTTPException(status_code=403, detail="Not allowed to decide this approval")
        if existing["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"Approval already {existing['status']}")
        options = (existing.get("payload") or {}).get("options") or []
        if choice == "allow_always" and options and "allow_always" not in options:
            choice = "allow_once"
        stored_note = note
        if choice == "allow_always":
            stored_note = ("[总是允许] " + stored_note).strip()
        if as_agent:
            stored_note = ("[智能体审批] " + stored_note).strip()
        decider_kind = "agent" if as_agent else "human"
        updated = await state.db.run(
            state.db.decide_approval_sync, approval_id, status, decider, stored_note, decider_kind
        )
        if not updated:
            raise HTTPException(status_code=409, detail="Approval could not be updated")
        tid = updated.get("thread_id")
        if as_agent and tid in state.approval_grants:
            grant = state.approval_grants[tid]
            grant["used"] = int(grant.get("used") or 0) + 1
            await state.db.run(state.db.save_approval_grant_sync, grant)

        state.notify_approval_waiters(approval_id)
        worker_meta = state.approval_worker_requests.pop(approval_id, None)
        if worker_meta:
            target_worker, req_id = worker_meta
            state.worker_request_approvals.pop((target_worker, req_id), None)
            legacy = state.agent_protocol(target_worker) < 4
            await state.send_to_agent(
                target_worker,
                {
                    "type": "approval_decision",
                    "approval_id": approval_id,
                    "request_id": req_id,
                    "decision": status if legacy else choice,
                    "choice": choice,
                    "decided_by": decider,
                    "decider_kind": decider_kind,
                    "note": stored_note,
                    "updated_input": updated_input if isinstance(updated_input, dict) else None,
                },
            )

        target_thread = state.threads.get(tid) if tid else None
        await state.send_to_humans(
            {"type": "approval_updated", "approval": updated}, thread=target_thread, agent_scope=target_agent or None
        )
        if target_thread and (as_agent or (existing.get("payload") or {}).get("kind") != "tool"):
            label = "已批准" if status == "approved" else "已拒绝"
            note_suffix = f"（理由：{note}）" if note else ""
            who = f"🤖 {decider}（智能体）" if as_agent else decider
            text = f"[审批{label} #{approval_id}] {who} {label} {updated['action']}：{updated['summary'][:200]}{note_suffix}"
            if as_agent:
                await state.system_note(target_thread, text, persist=True)
                await state.broadcast_thread_update(target_thread)
            else:
                await state.broadcast_message("system", text, [], tid, role="system", thread=target_thread)
        return updated

    @app.post("/api/approvals/{approval_id}/decide")
    async def decide_approval(
        approval_id: str, req: DecideApprovalRequest, request: Request, principal: Principal = Depends(require_operator)
    ):
        # AI clients (agent-kind tokens, or anything calling through the MCP bridge — even with an admin
        # token) are bound by the per-thread grant rules; only humans decide freely.
        via_mcp = (request.headers.get("X-AgentLoom-Client") or "").lower() == "mcp"
        as_agent = principal.is_agent or via_mcp
        updated = await perform_decision(
            approval_id, req.decision, req.note, req.updated_input, principal.name, principal, as_agent
        )
        return {"ok": True, "approval": updated}

    # ── Agent-to-agent approval grants (human-only switch per thread) ─────
    @app.get("/api/threads/{thread_id}/agent-approvals")
    async def get_agent_approval_grant(thread_id: str, principal: Principal = Depends(require_operator)):
        get_visible_thread(thread_id, principal)
        return {"thread_id": thread_id, "grant": state.grant_view(thread_id)}

    @app.put("/api/threads/{thread_id}/agent-approvals")
    async def put_agent_approval_grant(
        thread_id: str, req: AgentApprovalGrantRequest, admin: Principal = Depends(require_admin)
    ):
        thread = get_visible_thread(thread_id, admin)
        approvers = sorted({a.strip() for a in req.approvers if a and a.strip()})
        if not approvers:
            raise HTTPException(status_code=400, detail="approvers cannot be empty")
        minutes = max(1, min(int(req.minutes or 0), 7 * 24 * 60))
        max_decisions = max(1, min(int(req.max_decisions or 0), 1000))
        grant = {
            "thread_id": thread_id,
            "approvers": approvers,
            "expires_at": time.time() + minutes * 60,
            "max_decisions": max_decisions,
            "used": 0,
            "created_by": admin.name,
            "created_at": _utcnow(),
        }
        await state.db.run(state.db.save_approval_grant_sync, grant)
        state.approval_grants[thread_id] = grant
        await state.system_note(
            thread,
            f"[智能体互审已开启] {admin.name} 允许 {', '.join(approvers)} 在本线程互相审批非高危请求，"
            f"有效期 {minutes} 分钟，最多 {max_decisions} 次；高危操作仍需人类审批。",
            persist=True,
        )
        await state.broadcast_thread_update(thread)
        return {"ok": True, "grant": state.grant_view(thread_id)}

    @app.delete("/api/threads/{thread_id}/agent-approvals")
    async def delete_agent_approval_grant(thread_id: str, admin: Principal = Depends(require_admin)):
        thread = get_visible_thread(thread_id, admin)
        removed = await state.db.run(state.db.delete_approval_grant_sync, thread_id)
        state.approval_grants.pop(thread_id, None)
        if removed:
            await state.system_note(thread, f"[智能体互审已关闭] {admin.name} 收回了本线程的智能体审批权限。", persist=True)
            await state.broadcast_thread_update(thread)
        return {"ok": True, "removed": removed}

    # ── WebSocket Endpoint ────────────────────────────────────────────
    async def on_agent_frame(ws: WebSocket, agent_name: str, msg: dict) -> None:
        msg_type = msg.get("type")
        info = state.agents.get(agent_name)

        if msg_type == "status":
            state_str = (msg.get("state") or "idle").strip()
            tid = msg.get("thread_id")
            detail = (msg.get("detail") or "")[:200]
            if info is not None:
                if state_str in ("working", "queued"):
                    prev = info.get("working") or {}
                    same = prev.get("thread_id") == tid
                    info["working"] = {
                        "thread_id": tid,
                        "detail": detail,
                        "state": state_str,
                        "run_id": msg.get("run_id") or (prev.get("run_id") if same else ""),
                        "started_at": prev.get("started_at") if same and prev.get("started_at") else _utcnow(),
                        "preview": prev.get("preview", "") if same else "",
                        "tool": prev.get("tool") if same else None,
                    }
                else:
                    info["working"] = None
            await state.send_to_humans(
                {
                    "type": "agent_status",
                    "agent": agent_name,
                    "state": state_str,
                    "thread_id": tid,
                    "run_id": msg.get("run_id") or "",
                    "detail": detail,
                    "timestamp": _utcnow(),
                },
                agent_scope=agent_name,
            )
            return

        if msg_type == "run_event":
            tid = msg.get("thread_id")
            event = msg.get("event") if isinstance(msg.get("event"), dict) else {}
            kind = event.get("kind")
            if info is not None and info.get("working"):
                w = info["working"]
                if kind == "text":
                    w["preview"] = (w.get("preview", "") + str(event.get("delta") or ""))[-2000:]
                elif kind in ("tool_start", "tool_pending"):
                    w["tool"] = {"name": event.get("name"), "id": event.get("id")}
                elif kind == "tool_end":
                    w["tool"] = None
            target_thread = state.threads.get(tid) if tid else None
            await state.send_to_humans(
                {
                    "type": "run_event",
                    "agent": agent_name,
                    "run_id": msg.get("run_id") or "",
                    "stream_id": msg.get("stream_id") or "",
                    "thread_id": tid,
                    "seq": msg.get("seq") or 0,
                    "event": event,
                },
                thread=target_thread,
                agent_scope=agent_name,
            )
            return

        if msg_type == "stream_chunk":
            delta = str(msg.get("delta") or "")[:65536]
            if not delta:
                return
            tid = msg.get("thread_id")
            if state.agent_protocol(agent_name) >= 4:
                return  # v4 workers stream through run_event; stream_chunk is only for old hubs
            if info is not None and info.get("working"):
                prev = info["working"].get("preview", "")
                info["working"]["preview"] = (prev + delta)[-2000:]
            target_thread = state.threads.get(tid) if tid else None
            await state.send_to_humans(
                {
                    "type": "agent_stream",
                    "agent": agent_name,
                    "stream_id": (msg.get("stream_id") or "").strip(),
                    "thread_id": tid,
                    "delta": delta,
                    "seq": int(msg.get("seq") or 0),
                    "timestamp": _utcnow(),
                },
                thread=target_thread,
                agent_scope=agent_name,
            )
            return

        if msg_type == "approval_request":
            tid = (msg.get("thread_id") or "").strip() or None
            req_id = (msg.get("request_id") or "").strip()
            known_id = state.worker_request_approvals.get((agent_name, req_id)) if req_id else None
            if known_id:
                # Worker re-sent a still-pending request after reconnecting: keep the existing card.
                await ws.send_text(
                    json.dumps({"type": "approval_registered", "approval_id": known_id, "request_id": req_id, "status": "pending"})
                )
                return
            action = (msg.get("action") or "high-risk-action").strip()[:80]
            summary = (msg.get("summary") or "").strip()[:500]
            payload_obj = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
            if msg.get("options") and "options" not in payload_obj:
                payload_obj["options"] = msg.get("options")
            if msg.get("run_id"):
                payload_obj.setdefault("run_id", msg.get("run_id"))
            encoded = json.dumps(payload_obj, ensure_ascii=False, default=str)
            if len(encoded) > 60000 and isinstance(payload_obj.get("input"), dict):
                payload_obj["input"] = {"_truncated": encoded[:20000]}
            approval_id = f"apr_{int(time.time())}_{secrets.token_hex(4)}"
            record = await state.db.run(
                state.db.insert_approval_sync, approval_id, tid, agent_name, agent_name, action, summary, payload_obj
            )
            state.approval_worker_requests[approval_id] = (agent_name, req_id)
            state.worker_request_approvals[(agent_name, req_id)] = approval_id
            await ws.send_text(
                json.dumps(
                    {"type": "approval_registered", "approval_id": approval_id, "request_id": req_id, "status": "pending"},
                    ensure_ascii=False,
                )
            )
            target_thread = state.threads.get(tid) if tid else None
            await state.send_to_humans(
                {"type": "approval_created", "approval": record}, thread=target_thread, agent_scope=agent_name
            )
            await notify_agent_reviewers(record)
            if target_thread and payload_obj.get("kind") != "tool":
                await state.broadcast_message(
                    "system",
                    f"[需管理员审批 #{approval_id}] @{agent_name} 触发高危策略（{action}）：{summary}",
                    [],
                    tid,
                    role="system",
                    thread=target_thread,
                )
            return

        if msg_type == "aux_result":
            fut = state.aux_pending.get(str(msg.get("request_id") or ""))
            if fut and not fut.done():
                fut.set_result(msg)
            return

        if msg_type == "approval_decide":
            aid = (msg.get("approval_id") or "").strip()
            try:
                await perform_decision(aid, msg.get("decision") or "", msg.get("note") or "", None, agent_name, None, True)
                ok, err = True, ""
            except HTTPException as exc:
                ok, err = False, str(exc.detail)
            await ws.send_text(
                json.dumps({"type": "approval_decide_result", "approval_id": aid, "ok": ok, "error": err}, ensure_ascii=False)
            )
            if not ok:
                rec = await state.db.run(state.db.get_approval_sync, aid) if aid else None
                t = state.threads.get((rec or {}).get("thread_id") or msg.get("thread_id") or "")
                if t:
                    await state.system_note(t, f"[智能体审批未生效] {agent_name} 对 #{aid} 的决定被拒绝：{err}", persist=True)
            return

        if msg_type == "approval_cancel":
            req_id = (msg.get("request_id") or "").strip()
            approval_id = state.worker_request_approvals.pop((agent_name, req_id), None)
            if approval_id:
                state.approval_worker_requests.pop(approval_id, None)
                reason = (msg.get("reason") or "cancelled")[:40]
                updated = await state.db.run(state.db.decide_approval_sync, approval_id, "expired", "system", reason)
                if updated:
                    t = state.threads.get(updated.get("thread_id") or "")
                    await state.send_to_humans(
                        {"type": "approval_updated", "approval": updated}, thread=t, agent_scope=agent_name
                    )
            return

        if msg_type == "memory_save":
            req_id = str(msg.get("request_id") or "")

            async def _ack(**kw) -> None:
                if req_id:
                    await ws.send_text(json.dumps({"type": "memory_ack", "request_id": req_id, **kw}, ensure_ascii=False))

            content = str(msg.get("content") or "").strip()
            if not content:
                await _ack(ok=False, error="内容为空")
                return
            try:
                mem, action = await state.save_memory(
                    str(msg.get("scope") or "global"),
                    str(msg.get("title") or ""),
                    content,
                    created_by=agent_name,
                    thread_id=msg.get("thread_id"),
                    supersedes=str(msg.get("supersedes") or ""),
                    pin=bool(msg.get("pin")),
                )
            except Exception as exc:
                log.exception("memory_save failed")
                await _ack(ok=False, error=f"保存失败：{exc}")
                return
            await _ack(ok=True, memory_id=(mem or {}).get("id"), updated=action != "inserted", action=action)
            return

        if msg_type == "memory_forget":
            req_id = str(msg.get("request_id") or "")

            async def _ack_forget(**kw) -> None:
                if req_id:
                    await ws.send_text(json.dumps({"type": "memory_ack", "request_id": req_id, **kw}, ensure_ascii=False))

            mid = str(msg.get("memory_id") or "").strip()
            if not mid:
                await _ack_forget(ok=False, error="缺少 memory_id")
                return
            cur_mem = await state.db.run(state.db.get_memory_sync, mid)
            if not cur_mem or cur_mem.get("superseded_by"):
                await _ack_forget(ok=False, error="记忆不存在或已失效")
                return
            mscope = str(cur_mem.get("scope") or "")
            if mscope.startswith("agent:") and mscope != f"agent:{agent_name}":
                await _ack_forget(ok=False, error="无权归档其他节点的私有记忆")
                return
            updated = await state.db.run(state.db.update_memory_sync, mid, {"superseded_by": "forgotten"}, agent_name)
            if updated:
                await state.send_to_humans({"type": "memory_updated", "memory": updated})
            await _ack_forget(ok=True, memory_id=mid, title=(cur_mem.get("title") or mid))
            return

        if msg_type == "agent_usage":
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if info is not None and usage is not None:
                windows = usage.get("unifiedWindows") if isinstance(usage.get("unifiedWindows"), dict) else {}
                compact = {
                    "status": usage.get("status"),
                    "resets_at": usage.get("resetsAt"),
                    "windows": {
                        k: {"utilization": (v or {}).get("utilization"), "resets_at": (v or {}).get("resetsAt")}
                        for k, v in list(windows.items())[:6]
                        if isinstance(v, dict)
                    },
                    "updated": _utcnow(),
                }
                info["usage"] = compact
                await state.send_to_humans({"type": "agent_usage", "agent": agent_name, "usage": compact}, agent_scope=agent_name)
            return

        if msg_type == "fs_response":
            fut = state.fs_pending.get(msg.get("request_id") or "")
            if fut and not fut.done():
                fut.set_result(msg)
            return

        if msg_type == "message":
            await state.handle_message(agent_name, msg, sender_role="agent")
            return

        if msg_type == "reply":
            await state.handle_agent_reply(agent_name, msg)
            return

        if msg_type == "control_ack":
            log.info(
                f"Control ack from {agent_name}: action={msg.get('action')} ok={msg.get('ok')} detail={msg.get('detail', '')}"
            )
            return

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        await ws.accept()
        agent_name: Optional[str] = None
        role: str = "agent"
        principal: Optional[Principal] = None

        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=15)
            msg = json.loads(raw)
            if msg.get("type") != "register":
                await ws.send_text(json.dumps({"type": "error", "error": "First message must be register"}))
                await ws.close()
                return

            name = (msg.get("agent_name") or "").strip()
            token = msg.get("token") or msg.get("secret")
            role = (msg.get("role") or "agent").strip()
            meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}

            principal = await state.auth.authenticate(token)
            if not principal or not name:
                await ws.send_text(json.dumps({"type": "error", "error": "Invalid agent_name or token"}))
                await ws.close()
                return

            if role == "human":
                if not principal.is_operator:
                    await ws.send_text(json.dumps({"type": "error", "error": "Insufficient role for human UI"}))
                    await ws.close()
                    return
                agent_name = name
                state.connected_humans[ws] = (name, principal)
                state.ws_token_ids[ws] = principal.token_id
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "registered",
                            "agent": name,
                            "role": "human",
                            "principal": principal.to_dict(),
                            "ok": True,
                            "agents": state.build_agents_snapshot(principal),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                if not principal.is_worker or not principal.can_access_agent(name):
                    await ws.send_text(json.dumps({"type": "error", "error": f"Token not authorized for node '{name}'"}))
                    await ws.close()
                    return
                agent_name = name
                for old_ws, old_name in list(state.connected_agents.items()):
                    if old_name == name and old_ws != ws:
                        try:
                            await old_ws.send_text(json.dumps({"type": "replaced", "message": f"{name} reconnected elsewhere"}))
                            await old_ws.close()
                        except Exception:
                            pass
                        state.connected_agents.pop(old_ws, None)
                        state.ws_token_ids.pop(old_ws, None)

                state.ensure_agent(name, role="agent", meta=meta)
                state.connected_agents[ws] = name
                state.ws_token_ids[ws] = principal.token_id
                await ws.send_text(json.dumps({"type": "registered", "agent": name, "role": "agent", "ok": True}))
                await state.broadcast_agents_update()

            while True:
                data = await asyncio.wait_for(ws.receive_text(), timeout=300)
                msg = json.loads(data)
                msg_type = msg.get("type")

                if msg_type == "heartbeat":
                    if role != "human" and agent_name in state.agents:
                        state.agents[agent_name]["last_seen"] = time.time()
                        state.agents[agent_name]["stats"].cleanup()
                    await ws.send_text(json.dumps({"type": "heartbeat_ack", "ok": True}))
                    continue

                if role == "human":
                    if msg_type == "message":
                        sender_name = (msg.get("sender") or agent_name or "user").strip()
                        try:
                            await state.handle_message(sender_name, msg, sender_role="human", principal=principal)
                        except HTTPException as exc:
                            await ws.send_text(json.dumps({"type": "error", "error": str(exc.detail)}))
                    continue

                if agent_name:
                    await on_agent_frame(ws, agent_name, msg)

        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except Exception as exc:
            log.error(f"WebSocket error for {agent_name} ({role}): {exc}")
        finally:
            was_agent = ws in state.connected_agents
            state.connected_agents.pop(ws, None)
            state.connected_humans.pop(ws, None)
            state.ws_token_ids.pop(ws, None)
            if was_agent and agent_name and agent_name in state.agents:
                if state.get_agent_ws(agent_name) is None:
                    state.agents[agent_name]["working"] = None
                    await state.send_to_humans(
                        {
                            "type": "agent_status",
                            "agent": agent_name,
                            "state": "idle",
                            "thread_id": None,
                            "detail": "",
                            "timestamp": _utcnow(),
                        },
                        agent_scope=agent_name,
                    )
                await state.broadcast_agents_update()

    return app


app = create_app()
