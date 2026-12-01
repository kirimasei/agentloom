"""Workspace file access for the web console's file panel.

Every request is confined to the thread's workspace roots (its working directory plus
operator-configured extra dirs) and passes the same tool policy the agent itself obeys:
credential paths can never be read, protected / sensitive-config paths are read-only.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import stat
import time
from typing import Optional

from agentloom import pathutil
from agentloom.worker.claude.policy import ToolPolicy

MAX_LIST = 2000
MAX_READ = 2 * 1024 * 1024
MAX_WRITE = 5 * 1024 * 1024
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp")


class FSError(Exception):
    pass


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _inside(path: str, root: str) -> bool:
    # Windows-safe: drive letters, backslashes and case-insensitive comparison.
    return pathutil.is_within(path, root)


class WorkspaceFS:
    def __init__(self, policy: Optional[ToolPolicy] = None):
        self.policy = policy or ToolPolicy()

    # ── path handling ────────────────────────────────────────────────
    def resolve(self, roots: list[str], raw: str) -> tuple[str, str]:
        """Return (absolute real path, matching root). Raises FSError if outside every root."""
        clean_roots = [_real(os.path.expanduser(r)) for r in roots if r]
        if not clean_roots:
            raise FSError("这个节点没有可浏览的工作目录")
        raw = (raw or "").strip()
        base = clean_roots[0]
        target = os.path.expanduser(raw) if raw else base
        if not os.path.isabs(target):
            target = os.path.join(base, target)
        real = _real(target)
        for root in clean_roots:
            if _inside(real, root):
                return real, root
        raise FSError("路径不在这个对话的工作目录内")

    def _check(self, path: str, cwd: str, write: bool) -> None:
        decision = self.policy.check_path(path, cwd, write=write)
        if decision.action == "deny":
            raise FSError(decision.reason)
        if write and decision.action == "ask":
            raise FSError(decision.reason + "；文件面板不能修改这类路径，请让 Agent 在审批下修改")

    # ── operations ───────────────────────────────────────────────────
    def list(self, roots: list[str], raw: str) -> dict:
        path, root = self.resolve(roots, raw)
        self._check(path, root, write=False)
        if not os.path.isdir(path):
            raise FSError("不是目录")
        entries = []
        try:
            names = sorted(os.listdir(path))
        except PermissionError as exc:
            raise FSError(f"没有权限读取目录：{exc}") from exc
        truncated = len(names) > MAX_LIST
        for name in names[:MAX_LIST]:
            full = os.path.join(path, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                kind = "link"
                try:
                    tst = os.stat(full)
                    kind = "dir" if stat.S_ISDIR(tst.st_mode) else "file"
                    st = tst
                except OSError:
                    kind = "broken"
            else:
                kind = "dir" if stat.S_ISDIR(st.st_mode) else "file"
            blocked = self.policy.check_path(full, root, write=False).action == "deny"
            entries.append(
                {"name": name, "type": kind, "size": st.st_size if kind == "file" else 0, "mtime": st.st_mtime, "blocked": blocked}
            )
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        parent = os.path.dirname(path) if path != root else ""
        return {
            "path": path,
            "root": root,
            "roots": [_real(os.path.expanduser(r)) for r in roots if r],
            "parent": parent,
            "entries": entries,
            "truncated": truncated,
        }

    def read(self, roots: list[str], raw: str, max_bytes: int = MAX_READ) -> dict:
        path, root = self.resolve(roots, raw)
        self._check(path, root, write=False)
        if not os.path.isfile(path):
            raise FSError("文件不存在或不是普通文件")
        st = os.stat(path)
        limit = max(1, min(int(max_bytes or MAX_READ), MAX_READ))
        mime = mimetypes.guess_type(path)[0] or ""
        with open(path, "rb") as f:
            data = f.read(limit)
        out = {
            "path": path,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "mime": mime,
            "truncated": st.st_size > len(data),
            "writable": self.policy.check_path(path, root, write=True).action == "allow",
        }
        if mime in IMAGE_TYPES:
            out.update({"encoding": "base64", "binary": True, "content": base64.b64encode(data).decode("ascii")})
            return out
        if b"\x00" in data[:8192]:
            out.update({"encoding": "none", "binary": True, "content": ""})
            return out
        out.update({"encoding": "utf-8", "binary": False, "content": data.decode("utf-8", errors="replace")})
        return out

    def write(self, roots: list[str], raw: str, content: str, expected_mtime: Optional[float]) -> dict:
        path, root = self.resolve(roots, raw)
        self._check(path, root, write=True)
        payload = (content or "").encode("utf-8")
        if len(payload) > MAX_WRITE:
            raise FSError("内容过大（上限 5 MB）")
        if os.path.exists(path):
            if not os.path.isfile(path):
                raise FSError("目标不是普通文件")
            current = os.stat(path).st_mtime
            if expected_mtime is not None and abs(current - float(expected_mtime)) > 1e-6:
                raise FSError("文件在你打开之后已被修改（可能是 Agent 改的），请重新打开再保存")
        elif not os.path.isdir(os.path.dirname(path)):
            raise FSError("所在目录不存在")
        tmp = f"{path}.agentloom-{int(time.time() * 1000)}.tmp"
        mode = os.stat(path).st_mode & 0o7777 if os.path.exists(path) else 0o644
        with open(tmp, "wb") as f:
            f.write(payload)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        st = os.stat(path)
        return {"path": path, "size": st.st_size, "mtime": st.st_mtime}
