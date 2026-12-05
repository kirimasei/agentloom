"""Base adapter interface and registry for AgentLoom workers.

Adapters implement either the legacy ``invoke()`` (prompt in, text out, optional
text streaming) or the richer ``run()`` interface (structured run events, human
approvals, cancellation, per-thread settings and long-lived sessions).  The
default ``run()`` wraps ``invoke()`` so every legacy adapter keeps working.
"""

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

StreamCallback = Callable[[str], Awaitable[None]]
EventEmitter = Callable[[dict], Awaitable[None]]
ApprovalRequester = Callable[[dict], Awaitable[dict]]


async def _noop_emit(_event: dict) -> None:
    return None


async def _deny_all(_req: dict) -> dict:
    return {"decision": "deny", "note": "no approval channel"}


@dataclass
class RunContext:
    """Everything an adapter needs for one run (one incoming message)."""

    run_id: str
    thread_id: str
    sender: str
    content: str
    prompt: str
    raw_msg: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    attachments: list[dict] = field(default_factory=list)
    memories: list[dict] = field(default_factory=list)
    emit: EventEmitter = _noop_emit
    request_approval: ApprovalRequester = _deny_all


@dataclass
class RunResult:
    text: str
    ok: bool = True
    interrupted: bool = False
    error: str = ""
    meta: dict = field(default_factory=dict)


UnsolicitedHandler = Callable[[str, RunResult], Awaitable[None]]


class BaseAdapter(ABC):
    """Interface implemented by every worker backend adapter."""

    adapter_name: str = "base"
    #: adapters with their own conversation memory don't need history in every prompt
    keeps_session: bool = False

    async def invoke(
        self,
        prompt: str,
        thread_id: str,
        sender: str,
        raw_msg: dict,
        on_chunk: Optional[StreamCallback] = None,
    ) -> Optional[str]:
        """Execute a prompt against the underlying agent and return its reply text."""
        raise NotImplementedError

    async def run(self, ctx: RunContext) -> RunResult:
        """Run one message. Default: legacy ``invoke`` with text streaming."""

        async def on_chunk(delta: str) -> None:
            if delta:
                await ctx.emit({"kind": "text", "delta": delta})

        reply = await self.invoke(ctx.prompt, ctx.thread_id, ctx.sender, ctx.raw_msg, on_chunk=on_chunk)
        if reply is None:
            return RunResult(text="", ok=False, error="backend failed or timed out")
        return RunResult(text=reply, ok=True)

    async def cancel(self, thread_id: str) -> bool:
        """Ask the backend to stop the run for ``thread_id``. False = runner cancels the task."""
        return False

    async def apply_settings(self, thread_id: str, settings: dict) -> None:
        """Apply changed per-thread settings to a live session (if any)."""
        return None

    async def reset_session(self, thread_id: str) -> None:
        """Forget the conversation state of ``thread_id`` (next run starts fresh)."""
        return None

    async def close(self) -> None:
        return None

    def set_unsolicited_handler(self, handler: Optional[UnsolicitedHandler]) -> None:
        """Receive output the backend produced on its own (e.g. background task finished)."""
        return None

    def capabilities(self) -> dict:
        """Settings the UI may offer for this adapter (models, efforts, permission modes, features)."""
        return {"features": ["stream_text"]}

    def workspace_roots(self, thread_id: str, settings: dict) -> list[str]:
        """Directories the web file panel may browse for this thread ([] = file panel unsupported)."""
        return []

    def build_meta(self) -> dict:
        """Return adapter metadata reported to the Hub upon registration."""
        return {"backend": self.adapter_name}


def create_adapter(kind: str, **kwargs) -> BaseAdapter:
    """Instantiate a built-in adapter by name."""
    from agentloom.worker.adapters.cli_exec import CLIExecAdapter
    from agentloom.worker.adapters.echo import EchoAdapter
    from agentloom.worker.adapters.hermes import HermesAdapter
    from agentloom.worker.adapters.openai_compat import OpenAICompatAdapter
    from agentloom.worker.adapters.qwenpaw import QwenPawAdapter

    normalized = (kind or "hermes").strip().lower()
    timeout = int(kwargs.get("timeout") or 0) or 3600

    if normalized == "claude":
        from agentloom.worker.adapters.claude_code import ClaudeCodeAdapter

        return ClaudeCodeAdapter(
            claude_bin=kwargs.get("claude_bin") or "claude",
            workdir=kwargs.get("workdir") or "~",
            model=kwargs.get("model") or "",
            effort=kwargs.get("effort") or "",
            permission_mode=kwargs.get("permission_mode") or "manual",
            state_dir=kwargs.get("state_dir") or "",
            policy_file=kwargs.get("policy_file") or "",
            idle_timeout=int(kwargs.get("idle_timeout") or 0),
            max_duration=int(kwargs.get("max_duration") or 0),
            max_live_sessions=int(kwargs.get("max_live_sessions") or 2),
            session_idle_close=int(kwargs.get("session_idle_close") or 1800),
            add_dirs=kwargs.get("add_dirs") or [],
            extra_args=kwargs.get("claude_args") or [],
            system_prompt=kwargs.get("system_prompt") or "",
            yolo_policy=kwargs.get("yolo_policy") or "allow",
            aux_model=kwargs.get("aux_model") or "haiku",
        )
    if normalized == "codex":
        from agentloom.worker.adapters.codex_app import DEFAULT_AUX_MODEL, CodexAdapter

        return CodexAdapter(
            codex_bin=kwargs.get("codex_bin") or "codex",
            workdir=kwargs.get("workdir") or "~",
            model=kwargs.get("model") or "",
            effort=kwargs.get("effort") or "",
            permission_mode=kwargs.get("permission_mode") or "manual",
            sandbox=kwargs.get("codex_sandbox") or "workspace-write",
            network_access=bool(kwargs.get("codex_network")),
            state_dir=kwargs.get("state_dir") or "",
            policy_file=kwargs.get("policy_file") or "",
            idle_timeout=int(kwargs.get("idle_timeout") or 0),
            max_duration=int(kwargs.get("max_duration") or 0),
            add_dirs=kwargs.get("add_dirs") or [],
            system_prompt=kwargs.get("system_prompt") or "",
            yolo_policy=kwargs.get("yolo_policy") or "allow",
            aux_model=kwargs.get("aux_model") or DEFAULT_AUX_MODEL,
            codex_home=kwargs.get("codex_home") or "",
        )
    if normalized == "hermes":
        return HermesAdapter(
            api_url=kwargs.get("api_url"),
            api_key=kwargs.get("api_key"),
            hermes_env=kwargs.get("hermes_env") or "~/.hermes/.env",
            hermes_bin=kwargs.get("hermes_bin") or "hermes",
            model=kwargs.get("model") or "",
            effort=kwargs.get("effort") or "",
            system_prompt=kwargs.get("system_prompt") or "",
            timeout=timeout,
        )
    if normalized == "openai":
        return OpenAICompatAdapter(
            api_url=kwargs.get("api_url") or "http://127.0.0.1:8000",
            api_key=kwargs.get("api_key"),
            model=kwargs.get("model") or "gpt-4o",
            system_prompt=kwargs.get("system_prompt") or "",
            timeout=timeout,
        )
    if normalized == "qwenpaw":
        return QwenPawAdapter(
            api_url=kwargs.get("api_url") or "http://127.0.0.1:8088",
            timeout=timeout,
        )
    if normalized == "cli":
        return CLIExecAdapter(
            command=kwargs.get("cli_command"),
            preset=kwargs.get("preset") or "claude",
            timeout=timeout,
            idle_timeout=int(kwargs.get("idle_timeout") or 0),
            prompt_via=kwargs.get("prompt_via") or "auto",
            encoding=kwargs.get("cli_encoding") or "utf-8",
            cwd=kwargs.get("cli_cwd") or None,
        )
    if normalized == "echo":
        return EchoAdapter()
    if normalized == "files":
        from agentloom.worker.adapters.file_ops import FileOpsAdapter

        return FileOpsAdapter(kwargs.get("allow_dirs") or [], policy_file=kwargs.get("policy_file") or "")

    raise ValueError(f"Unknown adapter '{kind}'. Expected one of: claude, hermes, openai, qwenpaw, cli, echo, files")
