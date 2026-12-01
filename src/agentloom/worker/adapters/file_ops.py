"""Deterministic local file access (no LLM): ls / find / cat / get inside authorized directories.

Remote agents @mention a desktop node to browse files and pull them back as artifacts::

    @win-local roots
    @win-local ls D:\\Projects\\agentloom
    @win-local find *.md in D:\\Projects
    @win-local cat README.md 2000
    @win-local get D:\\Projects\\agentloom\\docs | docs.zip

Standalone (``--adapter files``) the leading ``/`` is optional.  In front of a model adapter
(``--file-commands``) only ``/ls /find /cat /get /roots`` lines are handled here; everything else
goes to the model.  Every path passes the same :class:`ToolPolicy` the agents obey (credential
paths are never listed, read or uploaded) and must lie inside one of the ``--allow-dir`` roots.
The roots also back the web console's file panel (``fs`` feature).
"""

from __future__ import annotations

import codecs
import fnmatch
import os
import re
import time
from typing import Optional

from agentloom import pathutil
from agentloom.protocol import MENTION_PATTERN
from agentloom.worker.adapters import BaseAdapter, RunContext, RunResult, StreamCallback
from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.fs import FSError, WorkspaceFS

COMMANDS = {
    "roots": "roots",
    "help": "help",
    "ls": "ls",
    "dir": "ls",
    "列出": "ls",
    "find": "find",
    "search": "find",
    "查找": "find",
    "cat": "cat",
    "read": "cat",
    "读取": "cat",
    "get": "get",
    "send": "get",
    "upload": "get",
    "发送": "get",
    "获取": "get",
}
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache",
             "$recycle.bin", "system volume information"}
MAX_LS_ENTRIES = 300
MAX_FIND_RESULTS = 200
MAX_FIND_VISITED = 100_000
DEFAULT_CAT_CHARS = 3000
MAX_CAT_CHARS = 20000
MAX_COMMANDS_PER_MESSAGE = 10

HELP_TEXT = (
    "可用文件命令（路径可写绝对路径，也可相对授权目录）:\n"
    "- `roots`：列出授权目录\n"
    "- `ls [路径]`：列目录\n"
    "- `find <通配或关键字> [in <目录>]`：递归查找文件名\n"
    "- `cat <文件> [最大字符数]`：预览文本\n"
    "- `get <文件或目录> [| 新文件名]`：作为 Artifact 回传（目录自动打包成 zip）"
)


def _human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def decode_text_head(head: bytes) -> Optional[str]:
    """Decode the start of a text file (BOM-aware UTF-8/16, then GB18030); None if it looks binary."""
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return codecs.getincrementaldecoder("utf-16")(errors="replace").decode(head)
    if b"\x00" in head[:8192]:
        return None
    if head.startswith(codecs.BOM_UTF8):
        head = head[3:]
    for enc in ("utf-8", "gb18030"):
        try:
            # final=False tolerates a multi-byte character cut at the read boundary
            return codecs.getincrementaldecoder(enc)(errors="strict").decode(head, final=False)
        except UnicodeDecodeError:
            continue
    return head.decode("utf-8", errors="replace")


def parse_commands(content: str, require_slash: bool) -> list[tuple[str, str]]:
    """[(command, argument)] parsed line by line; @mentions stripped, code blocks ignored."""
    text = re.sub(r"```[\s\S]*?```", " ", content or "")
    out: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = MENTION_PATTERN.sub("", raw).strip(" \t,，:：")
        if not line:
            continue
        has_slash = line.startswith("/")
        if require_slash and not has_slash:
            continue
        body = line[1:] if has_slash else line
        word, _, rest = body.partition(" ")
        cmd = COMMANDS.get(word.strip().lower())
        if cmd:
            out.append((cmd, rest.strip()))
            if len(out) >= MAX_COMMANDS_PER_MESSAGE:
                break
    return out


class FileOps:
    """The command implementations (shared by the standalone adapter and the router)."""

    def __init__(self, roots: list[str], policy: Optional[ToolPolicy] = None):
        self.roots = [pathutil.real(r.strip().strip('"')) for r in roots if r and r.strip()]
        if not self.roots:
            raise ValueError("file commands require at least one --allow-dir")
        self.policy = policy or ToolPolicy()
        self.fs = WorkspaceFS(self.policy)

    def run(self, cmd: str, arg: str) -> str:
        try:
            if cmd == "help":
                return HELP_TEXT
            if cmd == "roots":
                return "授权目录:\n" + "\n".join(f"- `{r}`" for r in self.roots)
            if cmd == "ls":
                return self._ls(arg)
            if cmd == "find":
                return self._find(arg)
            if cmd == "cat":
                return self._cat(arg)
            if cmd == "get":
                return self._get(arg)
        except FSError as exc:
            return f"⚠️ `{cmd} {arg}`：{exc}"
        except OSError as exc:
            return f"⚠️ `{cmd} {arg}` 失败：{exc.strerror or exc}"
        return HELP_TEXT

    def _resolve(self, raw: str) -> tuple[str, str]:
        raw = (raw or "").strip().strip('"').strip("'")
        if raw and not os.path.isabs(os.path.expanduser(raw)):
            # relative: first root where it exists, else the first root
            for root in self.roots:
                cand = os.path.join(root, raw)
                if os.path.exists(cand):
                    raw = cand
                    break
        path, root = self.fs.resolve(self.roots, raw)
        self.fs._check(path, root, write=False)
        return path, root

    def _ls(self, arg: str) -> str:
        if not arg and len(self.roots) > 1:
            return self.run("roots", "")
        path, _root = self._resolve(arg)
        if os.path.isfile(path):
            st = os.stat(path)
            return f"`{path}`：{_human_size(st.st_size)}，修改于 {time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))}"
        listing = self.fs.list(self.roots, path)
        rows = []
        for e in listing["entries"][:MAX_LS_ENTRIES]:
            if e.get("blocked"):
                rows.append(f"🔒 {e['name']}")
            elif e["type"] == "dir":
                rows.append(f"📁 {e['name']}/")
            else:
                mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["mtime"]))
                rows.append(f"📄 {e['name']}  ({_human_size(e['size'])}, {mtime})")
        n = len(listing["entries"])
        more = f"\n…还有 {n - MAX_LS_ENTRIES} 项未列出" if n > MAX_LS_ENTRIES else ""
        return f"`{path}`（{n} 项）\n```\n" + "\n".join(rows) + f"\n```{more}"

    def _find(self, arg: str) -> str:
        if not arg:
            return "用法：`find <通配或关键字> [in <目录>]`"
        pattern, scope = arg, ""
        m = re.match(r"^(.*?)\s+in\s+(.+)$", arg, re.IGNORECASE)
        if m:
            pattern, scope = m.group(1).strip(), m.group(2).strip()
        pattern = pattern.strip('"').strip("'")
        if not any(ch in pattern for ch in "*?["):
            pattern = f"*{pattern}*"
        pat_l = pattern.lower()
        bases = [self._resolve(scope)[0]] if scope else list(self.roots)
        results: list[str] = []
        visited = 0
        truncated = False
        for base in bases:
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not d.startswith(".")]
                for name in dirnames + filenames:
                    visited += 1
                    if not fnmatch.fnmatchcase(name.lower(), pat_l):
                        continue
                    full = os.path.join(dirpath, name)
                    if self.policy.check_path(full, base, write=False).action == "deny":
                        continue
                    results.append(full + (os.sep if name in dirnames else ""))
                    if len(results) >= MAX_FIND_RESULTS:
                        truncated = True
                        break
                if truncated or visited >= MAX_FIND_VISITED:
                    truncated = True
                    break
            if truncated:
                break
        if not results:
            return f"没有找到匹配 `{pattern}` 的文件（共扫描 {visited} 项）。"
        note = "\n…结果已截断，请用 `in <目录>` 缩小范围" if truncated else ""
        return f"匹配 `{pattern}` 的 {len(results)} 项：\n```\n" + "\n".join(results) + f"\n```{note}"

    def _cat(self, arg: str) -> str:
        limit = DEFAULT_CAT_CHARS
        m = re.match(r"^(.*\S)\s+(\d+)$", arg or "")
        if m and not os.path.exists(os.path.expanduser(arg.strip())):
            arg, limit = m.group(1), min(int(m.group(2)), MAX_CAT_CHARS)
        path, _root = self._resolve(arg)
        if not os.path.isfile(path):
            return f"⚠️ 不是文件：`{path}`（目录请用 ls 或 get）"
        with open(path, "rb") as f:
            head = f.read(limit * 4)
        text = decode_text_head(head)
        if text is None:
            return f"⚠️ `{path}` 看起来是二进制文件，请用 `get` 回传。"
        size = os.path.getsize(path)
        clipped = text[:limit]
        tail = f"\n…已截断（文件共 {_human_size(size)}），完整内容请用 `get`" if len(text) > limit or size > len(head) else ""
        fence = "~~~~" if "```" in clipped else "```"
        return f"`{path}`：\n{fence}\n{clipped}\n{fence}{tail}"

    def _get(self, arg: str) -> str:
        raw, _, custom = (arg or "").partition("|")
        raw, custom = raw.strip(), custom.strip()
        if not raw:
            return "用法：`get <文件或目录> [| 新文件名]`"
        path, _root = self._resolve(raw)
        if not os.path.exists(path):
            return f"⚠️ 不存在：`{path}`"
        directive = f"[[ARTIFACT_UPLOAD: {path} | {custom}]]" if custom else f"[[ARTIFACT_UPLOAD: {path}]]"
        kind = "目录（将打包为 zip）" if os.path.isdir(path) else "文件"
        return f"回传{kind} `{path}`：\n{directive}"

    def handle(self, content: str, require_slash: bool) -> Optional[str]:
        cmds = parse_commands(content, require_slash=require_slash)
        if not cmds:
            return None
        return "\n\n".join(self.run(c, a) for c, a in cmds)


class FileOpsAdapter(BaseAdapter):
    """``--adapter files``: a model-free file node."""

    adapter_name = "files"

    def __init__(self, roots: list[str], policy_file: str = "", policy: Optional[ToolPolicy] = None):
        self.policy = policy or ToolPolicy.load(policy_file or None)
        self.ops = FileOps(roots, self.policy)

    @property
    def roots(self) -> list[str]:
        return self.ops.roots

    def capabilities(self) -> dict:
        return {"features": ["stream_text", "fs"]}

    def workspace_roots(self, thread_id: str, settings: dict) -> list[str]:
        return list(self.ops.roots)

    def build_meta(self) -> dict:
        return {"backend": self.adapter_name, "file_roots": list(self.ops.roots)}

    async def invoke(self, prompt, thread_id, sender, raw_msg, on_chunk: Optional[StreamCallback] = None):
        reply = self.ops.handle((raw_msg or {}).get("content") or "", require_slash=False)
        if reply is None:
            reply = "没有识别到文件命令。\n" + HELP_TEXT
        if on_chunk:
            await on_chunk(reply)
        return reply


class FileCommandRouter(BaseAdapter):
    """``--file-commands``: handle ``/ls /find /cat /get /roots`` locally, delegate everything else.

    Transparent for the runner: attributes it wires (``node_name``, ``approver``, ``usage_handler``,
    ``policy`` ...) and every adapter hook are forwarded to the wrapped adapter.
    """

    _OWN = {"inner", "ops"}

    def __init__(self, inner: BaseAdapter, roots: list[str]):
        object.__setattr__(self, "inner", inner)
        object.__setattr__(self, "ops", FileOps(roots, getattr(inner, "policy", None)))

    def __getattr__(self, name):  # only called for attributes not found normally
        return getattr(object.__getattribute__(self, "inner"), name)

    def __setattr__(self, name, value):
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self.inner, name, value)

    @property
    def adapter_name(self) -> str:  # type: ignore[override]
        return f"{self.inner.adapter_name}+files"

    @property
    def keeps_session(self) -> bool:  # type: ignore[override]
        return self.inner.keeps_session

    async def run(self, ctx: RunContext) -> RunResult:
        reply = self.ops.handle(ctx.content, require_slash=True)
        if reply is None:
            return await self.inner.run(ctx)
        await ctx.emit({"kind": "text", "delta": reply})
        return RunResult(text=reply, ok=True)

    async def invoke(self, prompt, thread_id, sender, raw_msg, on_chunk=None):
        reply = self.ops.handle((raw_msg or {}).get("content") or "", require_slash=True)
        if reply is None:
            return await self.inner.invoke(prompt, thread_id, sender, raw_msg, on_chunk=on_chunk)
        if on_chunk:
            await on_chunk(reply)
        return reply

    async def cancel(self, thread_id: str) -> bool:
        return await self.inner.cancel(thread_id)

    async def apply_settings(self, thread_id: str, settings: dict) -> None:
        await self.inner.apply_settings(thread_id, settings)

    async def reset_session(self, thread_id: str) -> None:
        await self.inner.reset_session(thread_id)

    async def close(self) -> None:
        await self.inner.close()

    def set_unsolicited_handler(self, handler) -> None:
        self.inner.set_unsolicited_handler(handler)

    def capabilities(self) -> dict:
        caps = dict(self.inner.capabilities() or {})
        caps["features"] = list(dict.fromkeys([*(caps.get("features") or []), "fs"]))
        return caps

    def workspace_roots(self, thread_id: str, settings: dict) -> list[str]:
        return list(dict.fromkeys([*self.inner.workspace_roots(thread_id, settings), *self.ops.roots]))

    def build_meta(self) -> dict:
        meta = dict(self.inner.build_meta() or {})
        meta["backend"] = self.adapter_name
        meta["file_roots"] = list(self.ops.roots)
        return meta
