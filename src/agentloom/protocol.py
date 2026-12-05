"""Shared zero-dependency protocol helpers for AgentLoom."""

from __future__ import annotations

import os
import re
import shlex
from typing import Optional

MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9_][\w-]*)")
ARTIFACT_UPLOAD_PATTERN = re.compile(r"^\s*\[\[ARTIFACT_UPLOAD:\s*(.+?)\s*\]\]\s*$", re.MULTILINE)
ARTIFACT_ID_PATTERN = re.compile(r"\b(art_\d+_[0-9a-fA-F]{6,16})\b")

_SENSITIVE_FILENAMES = {
    ".env",
    "auth.json",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
    "known_hosts",
    "shadow",
    "gshadow",
    "sudoers",
    ".credentials.json",
    ".git-credentials",
    ".netrc",
    "_netrc",
    ".pypirc",
    "ntuser.dat",
    "login data",
    "cookies",
    "local state",
}
_SENSITIVE_EXTENSIONS = (".token", ".pem", ".key", ".p12", ".pfx", ".kdbx", ".ppk")
_SENSITIVE_DIR_FRAGMENTS = (
    "/.secrets/",
    "/.ssh/",
    "/.agentloom-worker/",
    "/.aws/",
    "/.gnupg/",
    "/.kube/",
    "/.docker/config.json",
    "/.config/gh/",
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    # Windows credential / registry stores (paths are compared lower-case with '/' separators)
    "/windows/system32/config/",
    "/appdata/roaming/microsoft/credentials/",
    "/appdata/local/microsoft/credentials/",
    "/appdata/roaming/microsoft/protect/",
)


def extract_artifact_upload_directives(content: str) -> list[tuple[str, Optional[str]]]:
    """Extract deduplicated [[ARTIFACT_UPLOAD: path | custom_name]] directives outside code blocks."""
    text = re.sub(r"```[\s\S]*?```", " ", content or "")
    seen: set[tuple[str, Optional[str]]] = set()
    directives: list[tuple[str, Optional[str]]] = []
    for raw_inner in ARTIFACT_UPLOAD_PATTERN.findall(text):
        if "|" in raw_inner:
            raw_path, _, raw_name = raw_inner.partition("|")
            path_str = raw_path.strip().strip('"').strip("'")
            custom_name: Optional[str] = raw_name.strip().strip('"').strip("'") or None
        else:
            path_str = raw_inner.strip().strip('"').strip("'")
            custom_name = None
        if not path_str:
            continue
        item = (path_str, custom_name)
        if item not in seen:
            seen.add(item)
            directives.append(item)
    return directives


APPROVAL_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*\[\[(APPROVE|REJECT):\s*(apr_[A-Za-z0-9_]+)\s*(?:\|\s*([^\]\n]*?))?\s*\]\][ \t]*$",
    re.MULTILINE,
)


def extract_approval_directives(content: str) -> list[tuple[str, str, str]]:
    """[(decision 'approved'|'rejected', approval_id, note)] from [[APPROVE: id | why]] / [[REJECT: id | why]] lines."""
    text = re.sub(r"```[\s\S]*?```", " ", content or "")
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for verb, aid, note in APPROVAL_DIRECTIVE_PATTERN.findall(text):
        if aid in seen:
            continue
        seen.add(aid)
        out.append(("approved" if verb == "APPROVE" else "rejected", aid, (note or "").strip()))
    return out


def format_memories(memories: list[dict], header: str = "[共享长期记忆]") -> str:
    """Prompt block: core memories (always valid) first, then the ones relevant to this message."""
    if not memories:
        return ""
    core = [m for m in memories if m.get("tier") == "core"]
    rel = [m for m in memories if m.get("tier") != "core"]
    lines = [header]
    def _line(m: dict) -> str:
        mid = f"[{m.get('id')}] " if m.get("id") else ""
        return f"- {mid}({m.get('scope')}) {m.get('title')}: {m.get('content')}"

    if core:
        lines.append("核心（始终有效）：")
        lines += [_line(m) for m in core]
    if rel:
        lines.append("与本条消息相关：" if core else "相关记忆：")
        lines += [_line(m) for m in rel]
    return "\n".join(lines)


def format_pending_approvals(items: list[dict]) -> str:
    """Prompt block listing approvals this agent may decide (thread has an active human grant)."""
    if not items:
        return ""
    lines = [
        "[待你审查的审批请求]（用户已在本线程开启智能体互审。请独立判断请求是否合规、必要、安全；"
        "不确定就拒绝并说明。决定写在最终回复里、单独一行："
        "`[[APPROVE: <id> | 理由]]` 或 `[[REJECT: <id> | 理由]]`，理由必填）"
    ]
    for a in items[:10]:
        line = f"- #{a.get('id')} 来自 {a.get('requester')}"
        if a.get("target_agent") and a.get("target_agent") != a.get("requester"):
            line += f"（目标节点 {a.get('target_agent')}）"
        line += f"：{a.get('action')} — {str(a.get('summary') or '')[:400]}"
        if a.get("input"):
            line += f"\n  输入: {str(a.get('input'))[:800]}"
        lines.append(line)
    return "\n".join(lines)


MEMORY_BLOCK_PATTERN = re.compile(
    r"^[ \t]*\[\[MEMORY:\s*([^\]|\n]+?)\s*(?:\|\s*([^\]\n]*?))?\s*\]\][ \t]*\n(.*?)\n?[ \t]*\[\[/MEMORY\]\][ \t]*$",
    re.MULTILINE | re.DOTALL,
)
MEMORY_FORGET_PATTERN = re.compile(
    r"^[ \t]*\[\[MEMORY_FORGET:\s*([^\]|\n]+?)\s*(?:\|\s*([^\]\n]*?))?\s*\]\][ \t]*$",
    re.MULTILINE,
)
VALID_MEMORY_SCOPE = re.compile(r"^(global|project:[\w.\-]{1,64}|agent:[\w.\-]{1,64}|thread:[\w.\-]{1,80})$")


def normalize_memory_scope(scope: str) -> str:
    s = (scope or "").strip().lower().replace(" ", "")
    return s if VALID_MEMORY_SCOPE.match(s) else "global"


def _split_code(text: str) -> list[str]:
    return re.split(r"(```[\s\S]*?```)", text or "")


def extract_memory_directives(content: str) -> list[dict]:
    """Extract [[MEMORY: scope | title]] … [[/MEMORY]] blocks that are outside code fences."""
    items: list[dict] = []
    parts = _split_code(content)
    for idx in range(0, len(parts), 2):
        for m in MEMORY_BLOCK_PATTERN.finditer(parts[idx]):
            body = (m.group(3) or "").strip()
            if not body:
                continue
            title, opts = parse_title_options(m.group(2) or "")
            title = title or body.splitlines()[0][:60]
            item = {"scope": normalize_memory_scope(m.group(1)), "title": title[:120], "content": body[:20000]}
            if opts.get("supersedes"):
                item["supersedes"] = opts["supersedes"][:64]
            if opts.get("pin"):
                item["pin"] = True
            items.append(item)
    return items


def parse_title_options(raw_title: str) -> tuple[str, dict]:
    """``"标题 | supersedes=mem_x | pin"`` -> ("标题", {"supersedes": "mem_x", "pin": True})."""
    parts = [p.strip() for p in (raw_title or "").split("|")]
    title = parts[0] if parts else ""
    opts: dict = {}
    for p in parts[1:]:
        if not p:
            continue
        k, sep, v = p.partition("=")
        k = k.strip().lower()
        if k in ("supersedes", "replace", "replaces"):
            opts["supersedes"] = v.strip()
        elif k in ("pin", "pinned", "core"):
            opts["pin"] = (v.strip().lower() not in ("0", "false", "no")) if sep else True
    return title, opts


def replace_memory_directives(content: str, receipts: list[str]) -> str:
    """Replace memory blocks (outside code fences), in order, with per-item receipts.

    ``receipts`` lines up with :func:`extract_memory_directives` (blocks with an empty body are dropped).
    """
    parts = _split_code(content)
    it = iter(receipts)

    def _sub(m: re.Match) -> str:
        if not (m.group(3) or "").strip():
            return ""
        return next(it, None) or f"🧠 已记住（{normalize_memory_scope(m.group(1))}）"

    for idx in range(0, len(parts), 2):
        parts[idx] = MEMORY_BLOCK_PATTERN.sub(_sub, parts[idx])
    return "".join(parts)


def extract_memory_forget_directives(content: str) -> list[dict]:
    """Extract [[MEMORY_FORGET: mem_id | optional reason]] lines outside code fences."""
    items: list[dict] = []
    parts = _split_code(content)
    for idx in range(0, len(parts), 2):
        for m in MEMORY_FORGET_PATTERN.finditer(parts[idx]):
            mid = (m.group(1) or "").strip()[:64]
            if not mid:
                continue
            items.append({"memory_id": mid, "reason": (m.group(2) or "").strip()[:200]})
    return items


def replace_memory_forget_directives(content: str, receipts: list[str]) -> str:
    """Replace [[MEMORY_FORGET: ...]] lines outside code fences with receipts."""
    parts = _split_code(content)
    it = iter(receipts)

    def _sub(m: re.Match) -> str:
        mid = (m.group(1) or "").strip()
        if not mid:
            return ""
        return next(it, None) or f"🧹 已归档记忆：{mid}"

    for idx in range(0, len(parts), 2):
        parts[idx] = MEMORY_FORGET_PATTERN.sub(_sub, parts[idx])
    return "".join(parts)


def strip_memory_directives(content: str) -> str:
    """Replace memory blocks (outside code fences) with a short receipt line."""
    parts = _split_code(content)

    def _receipt(m: re.Match) -> str:
        title = (m.group(2) or "").strip() or (m.group(3) or "").strip().splitlines()[0][:60]
        return f"🧠 已记住（{normalize_memory_scope(m.group(1))}）：{title}"

    for idx in range(0, len(parts), 2):
        parts[idx] = MEMORY_BLOCK_PATTERN.sub(_receipt, parts[idx])
    return "".join(parts)


def sanitize_artifact_filename(filename: str) -> str:
    """Keep basename only and replace unsafe characters for artifact filenames."""
    base = os.path.basename((filename or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned[:120] or "artifact.bin"


def is_sensitive_artifact_path(path: str) -> Optional[str]:
    """Return a denial reason if path points to a credential/secret file, else None."""
    try:
        resolved = os.path.realpath(os.path.expanduser(path))
    except OSError:
        resolved = os.path.abspath(os.path.expanduser(path))
    norm = resolved.replace("\\", "/").lower()
    fname = os.path.basename(norm)

    if fname in _SENSITIVE_FILENAMES or fname.startswith(".env."):
        return f"Refused sensitive file '{fname}'"
    if fname.startswith("id_rsa.") or fname.startswith("id_ed25519."):
        return f"Refused SSH key file '{fname}'"
    if any(fname.endswith(ext) for ext in _SENSITIVE_EXTENSIONS):
        return f"Refused credential extension '{fname}'"
    for frag in _SENSITIVE_DIR_FRAGMENTS:
        if frag in norm or norm.endswith(frag.rstrip("/")):
            return f"Refused sensitive path matching '{frag}'"
    return None


def extract_mentions(content: str, exclude: Optional[str] = None) -> list[str]:
    """Extract deduplicated @mentions while ignoring code blocks, inline code, and emails."""
    text = content or ""
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`[^`\n]*`", " ", text)
    found = MENTION_PATTERN.findall(text)
    seen: set[str] = set()
    res: list[str] = []
    for item in found:
        if exclude and item == exclude:
            continue
        if item not in seen:
            seen.add(item)
            res.append(item)
    return res


def make_topic(content: str) -> str:
    """Derive a concise thread topic by stripping leading @mentions."""
    cleaned = re.sub(r"^(?:@[A-Za-z0-9_][\w-]*[\s,，:：]*)+", "", (content or "").strip()).strip()
    first_line = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
    if not first_line:
        first_line = next((ln.strip() for ln in (content or "").strip().splitlines() if ln.strip()), "")
    return first_line[:60]


def infer_role(sender: str) -> str:
    """Infer message sender role from well-known prefixes."""
    if sender == "system":
        return "system"
    low = (sender or "").lower()
    if sender in ("user", "human") or low.startswith("web-"):
        return "human"
    if any(k in low for k in ("antigravity", "codex", "claude", "cursor", "local", "mcp")):
        return "mcp"
    return "agent"


def to_ws_url(hub_url: str) -> str:
    """Convert an HTTP(S) or WS(S) hub base URL into a /ws endpoint URL."""
    url = (hub_url or "").strip().rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[8:]
    elif url.startswith("http://"):
        url = "ws://" + url[7:]
    if not url.endswith("/ws"):
        url = f"{url}/ws"
    return url


def to_http_url(server_url: str) -> str:
    """Convert a WS(S) or HTTP(S) server URL into an HTTP(S) base URL."""
    url = (server_url or "").strip().rstrip("/")
    if url.startswith("wss://"):
        url = "https://" + url[6:]
    elif url.startswith("ws://"):
        url = "http://" + url[5:]
    if url.endswith("/ws"):
        url = url[:-3]
    return url.rstrip("/")


def build_mcp_config_snippet(hub_url: str, token: str, sender: str = "local-agent") -> dict:
    """Generate a ready-to-paste MCP client configuration snippet."""
    base_url = to_http_url(hub_url)
    return {
        "mcpServers": {
            "agentloom": {
                "command": "uvx",
                "args": ["--from", "agentloom", "agentloom-mcp"],
                "env": {
                    "AGENTLOOM_URL": base_url,
                    "AGENTLOOM_TOKEN": token,
                    "AGENTLOOM_SENDER": sender,
                },
            }
        },
        "_pythonFallback": {
            "command": "python3",
            "args": ["-m", "agentloom.mcp"],
            "env": {
                "AGENTLOOM_URL": base_url,
                "AGENTLOOM_TOKEN": token,
                "AGENTLOOM_SENDER": sender,
            },
        },
    }


def build_worker_command(
    ws_url: str,
    token: str,
    name: str,
    adapter: str = "hermes",
) -> str:
    """Generate a shell-safe worker startup command."""
    endpoint = to_ws_url(ws_url)
    parts = [
        "agentloom",
        "worker",
        "--name",
        shlex.quote(name),
        "--server",
        shlex.quote(endpoint),
        "--adapter",
        shlex.quote(adapter),
        "--token",
        shlex.quote(token),
    ]
    return " ".join(parts)
