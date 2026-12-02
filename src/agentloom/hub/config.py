"""Environment-driven configuration for AgentLoom Hub.

Limits default to "practically unlimited"; set them via environment variables when
you want guard rails (0 always means "no limit").
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class HubConfig:
    host: str = "0.0.0.0"
    port: int = 3000
    data_dir: str = "./data"
    admin_token: str = ""
    #: total messages per thread before auto-close (0 = unlimited)
    max_rounds: int = 0
    #: replies per agent per hour (0 = unlimited); over the limit replies are kept but not forwarded
    max_replies_per_hour: int = 0
    #: consecutive agent→agent hand-offs without a human message (0 = unlimited)
    max_agent_hops: int = 40
    agent_alive_timeout: int = 90
    #: recent messages sent to an agent with each task
    recent_context_limit: int = 40
    #: max artifact size in MB
    max_artifact_mb: int = 4096
    #: chunk size advertised to uploaders (MB); keep below proxy body limits (Cloudflare: 100)
    upload_chunk_mb: int = 8
    #: largest single message stored inline (characters)
    max_message_chars: int = 2_000_000
    #: messages per thread kept in memory (older ones are read from SQLite on demand)
    memory_tail: int = 300
    #: shared memories injected into each task (max items)
    inject_memories: int = 40
    #: character budget for core (pinned) memories, injected every time
    inject_core_chars: int = 1500
    #: character budget for relevance-ranked memories
    inject_memory_chars: int = 6000
    #: upper bound for /api/send wait_for_reply (seconds)
    send_wait_max: int = 3600
    #: generate a short LLM title after the first reply (needs an online node with the "aux" feature)
    auto_title: bool = True
    #: write a summary memory when a thread is closed
    auto_summary: bool = True
    #: preferred node for titles/summaries (default: the replying node, else any aux-capable node)
    aux_agent: str = ""
    #: move idle 杂活 (chore) threads to 归档 after N days (0 = never)
    archive_chore_days: int = 7

    @property
    def db_path(self) -> str:
        return str(Path(self.data_dir) / "agentloom.db")

    @property
    def admin_token_path(self) -> str:
        return str(Path(self.data_dir) / "admin.token")

    @property
    def artifacts_dir(self) -> str:
        return str(Path(self.data_dir) / "artifacts")

    @property
    def uploads_dir(self) -> str:
        return str(Path(self.data_dir) / "uploads")

    @classmethod
    def from_env(cls) -> "HubConfig":
        admin_token = (os.environ.get("AGENTLOOM_ADMIN_TOKEN") or os.environ.get("AGENT_CHAT_SECRET") or "").strip()
        if not admin_token:
            token_file = os.environ.get("AGENTLOOM_ADMIN_TOKEN_FILE", "").strip()
            if token_file and os.path.isfile(token_file):
                try:
                    with open(token_file, "r", encoding="utf-8") as f:
                        admin_token = f.read().strip()
                except OSError:
                    pass
        d = cls()
        return cls(
            host=os.environ.get("AGENTLOOM_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_int_env("AGENTLOOM_PORT", 3000),
            data_dir=os.environ.get("AGENTLOOM_DATA_DIR", "./data").strip() or "./data",
            admin_token=admin_token,
            max_rounds=_int_env("AGENTLOOM_MAX_ROUNDS", d.max_rounds),
            max_replies_per_hour=_int_env("AGENTLOOM_MAX_REPLIES_PER_HOUR", d.max_replies_per_hour),
            max_agent_hops=_int_env("AGENTLOOM_MAX_AGENT_HOPS", d.max_agent_hops),
            agent_alive_timeout=_int_env("AGENTLOOM_AGENT_TIMEOUT", d.agent_alive_timeout),
            recent_context_limit=_int_env("AGENTLOOM_CONTEXT_LIMIT", d.recent_context_limit),
            max_artifact_mb=_int_env("AGENTLOOM_MAX_ARTIFACT_MB", d.max_artifact_mb),
            upload_chunk_mb=_int_env("AGENTLOOM_UPLOAD_CHUNK_MB", d.upload_chunk_mb),
            max_message_chars=_int_env("AGENTLOOM_MAX_MESSAGE_CHARS", d.max_message_chars),
            memory_tail=_int_env("AGENTLOOM_MEMORY_TAIL", d.memory_tail),
            inject_memories=_int_env("AGENTLOOM_INJECT_MEMORIES", d.inject_memories),
            inject_core_chars=_int_env("AGENTLOOM_INJECT_CORE_CHARS", d.inject_core_chars),
            inject_memory_chars=_int_env("AGENTLOOM_INJECT_MEMORY_CHARS", d.inject_memory_chars),
            send_wait_max=_int_env("AGENTLOOM_SEND_WAIT_MAX", d.send_wait_max),
            auto_title=os.environ.get("AGENTLOOM_AUTO_TITLE", "1").lower() not in ("0", "false", "no"),
            auto_summary=os.environ.get("AGENTLOOM_AUTO_SUMMARY", "1").lower() not in ("0", "false", "no"),
            aux_agent=os.environ.get("AGENTLOOM_AUX_AGENT", "").strip(),
            archive_chore_days=_int_env("AGENTLOOM_ARCHIVE_CHORE_DAYS", d.archive_chore_days),
        )

    def resolve_admin_token(self) -> tuple[str, bool]:
        """Return (admin_token, was_generated). Persists generated tokens under data_dir."""
        if self.admin_token:
            return self.admin_token, False

        os.makedirs(self.data_dir, exist_ok=True)
        tok_path = self.admin_token_path
        if os.path.isfile(tok_path):
            with open(tok_path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                return existing, False

        generated = f"al_adm_{secrets.token_hex(24)}"
        with open(tok_path, "w", encoding="utf-8") as f:
            f.write(generated)
        try:
            os.chmod(tok_path, 0o600)
        except OSError:
            pass
        return generated, True
