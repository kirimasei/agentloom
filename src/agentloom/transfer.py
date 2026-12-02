"""File transfer helpers shared by worker, MCP server and CLI.

* chunked + resumable uploads (``/api/uploads``), so files of any size pass through
  reverse proxies with per-request body limits (Cloudflare: 100 MB)
* streaming downloads with HTTP Range resume and SHA-256 verification
* directories are zipped on the fly (credential files are skipped)

The async helpers need ``httpx``; the ``*_sync`` helpers use only the stdlib so the
zero-dependency MCP server can use them too.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Callable, Optional

from agentloom.protocol import is_sensitive_artifact_path, sanitize_artifact_filename

CHUNK_SIZE = 8 * 1024 * 1024
LEGACY_MAX_BYTES = 48 * 1024 * 1024
ZIP_MAX_FILES = 50_000
ProgressCallback = Callable[[int, int], Any]


class TransferError(RuntimeError):
    pass


def auth_headers(token: str) -> dict[str, str]:
    return {"X-Token": token, "Authorization": f"Bearer {token}"}


def guess_type(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime or "application/octet-stream"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def zip_directory(
    src_dir: str, dest_zip: Optional[str] = None, max_bytes: int = 0, max_files: int = 0
) -> tuple[str, int, list[str]]:
    """Zip ``src_dir`` (skipping credential files and VCS/cache dirs). Returns (zip_path, files, skipped).

    With ``max_bytes`` / ``max_files`` the archive is abandoned (and removed) as soon as a limit is hit.
    """
    src = os.path.abspath(os.path.expanduser(src_dir))
    if dest_zip is None:
        fd, dest_zip = tempfile.mkstemp(prefix="agentloom-", suffix=".zip")
        os.close(fd)
    skipped: list[str] = []
    count = 0
    raw_total = 0
    skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
    try:
        with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d not in skip_dirs]
                for fn in files:
                    full = os.path.join(root, fn)
                    rel = os.path.relpath(full, os.path.dirname(src))
                    if is_sensitive_artifact_path(full):
                        skipped.append(rel)
                        continue
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    count += 1
                    if max_files and count > max_files:
                        raise TransferError(f"directory has more than {max_files} files")
                    zf.write(full, rel)
                    raw_total += os.path.getsize(full)
                    # compressed size is only known once flushed; raw input is checked against a 4x margin
                    if max_bytes and (raw_total > max_bytes * 4 or os.path.getsize(dest_zip) > max_bytes):
                        raise TransferError(f"archive exceeds {max_bytes // (1024 * 1024)} MB limit")
        if max_bytes and os.path.getsize(dest_zip) > max_bytes:
            raise TransferError(f"archive exceeds {max_bytes // (1024 * 1024)} MB limit")
    except BaseException:
        with _suppress():
            os.remove(dest_zip)
        raise
    return dest_zip, count, skipped


def prepare_upload_source(path: str, max_bytes: int = 0) -> tuple[str, str, bool, str]:
    """Resolve a path for upload. Returns (file_path, default_name, is_temp, note)."""
    full = os.path.abspath(os.path.expanduser(path))
    deny = is_sensitive_artifact_path(full)
    if deny:
        raise TransferError(deny)
    if os.path.isdir(full):
        zpath, count, skipped = zip_directory(full, max_bytes=max_bytes, max_files=ZIP_MAX_FILES)
        note = f"目录已打包为 zip（{count} 个文件" + (f"，跳过 {len(skipped)} 个敏感文件" if skipped else "") + "）"
        return zpath, (os.path.basename(full.rstrip("/")) or "folder") + ".zip", True, note
    if not os.path.isfile(full):
        raise TransferError("file does not exist")
    return full, os.path.basename(full), False, ""


# ── async (httpx) ─────────────────────────────────────────────────────
async def upload_file_async(
    client: Any,
    base_url: str,
    token: str,
    path: str,
    filename: Optional[str] = None,
    thread_id: Optional[str] = None,
    content_type: Optional[str] = None,
    chunk_size: int = CHUNK_SIZE,
    on_progress: Optional[ProgressCallback] = None,
    max_bytes: int = 0,
) -> dict:
    """Upload a file or directory to the hub; returns the artifact metadata."""
    src, default_name, is_temp, note = prepare_upload_source(path, max_bytes=max_bytes)
    try:
        size = os.path.getsize(src)
        if max_bytes and size > max_bytes:
            raise TransferError(f"size {size} B exceeds limit {max_bytes} B")
        name = sanitize_artifact_filename(filename or default_name)
        ctype = content_type or guess_type(name)
        digest = sha256_file(src)
        headers = auth_headers(token)
        base = base_url.rstrip("/")
        r = await client.post(
            f"{base}/api/uploads",
            headers=headers,
            json={"filename": name, "size": size, "content_type": ctype, "thread_id": thread_id, "sha256": digest},
        )
        if r.status_code in (404, 405):
            if size > LEGACY_MAX_BYTES:
                raise TransferError("hub does not support chunked uploads and file is too large for legacy upload")
            import base64

            with open(src, "rb") as f:
                body = {
                    "filename": name,
                    "content_base64": base64.b64encode(f.read()).decode("ascii"),
                    "thread_id": thread_id,
                    "content_type": ctype,
                }
            r = await client.post(f"{base}/api/artifacts", headers=headers, json=body)
            if r.status_code >= 400:
                raise TransferError(f"HTTP {r.status_code}: {r.text[:300]}")
            art = r.json().get("artifact") or {}
            if note:
                art["note"] = note
            return art
        if r.status_code >= 400:
            raise TransferError(f"HTTP {r.status_code}: {r.text[:300]}")
        info = r.json()
        upload_id = info["upload_id"]
        offset = int(info.get("received") or 0)
        step = int(info.get("chunk_size") or chunk_size) or chunk_size
        with open(src, "rb") as f:
            while offset < size:
                f.seek(offset)
                data = f.read(min(step, size - offset))
                for attempt in range(5):
                    try:
                        r = await client.put(
                            f"{base}/api/uploads/{upload_id}",
                            params={"offset": offset},
                            headers={**headers, "Content-Type": "application/octet-stream"},
                            content=data,
                        )
                    except Exception as exc:
                        if attempt == 4:
                            raise TransferError(f"chunk upload failed: {exc}") from exc
                        await _async_sleep(1.5 * (attempt + 1))
                        continue
                    if r.status_code == 409:
                        st = await client.get(f"{base}/api/uploads/{upload_id}", headers=headers)
                        offset = int(st.json().get("received") or 0)
                        break
                    if r.status_code >= 500 and attempt < 4:
                        await _async_sleep(1.5 * (attempt + 1))
                        continue
                    if r.status_code >= 400:
                        raise TransferError(f"HTTP {r.status_code}: {r.text[:300]}")
                    offset = int(r.json().get("received") or offset + len(data))
                    break
                if on_progress:
                    res = on_progress(offset, size)
                    if hasattr(res, "__await__"):
                        await res
        r = await client.post(f"{base}/api/uploads/{upload_id}/complete", headers=headers)
        if r.status_code >= 400:
            raise TransferError(f"HTTP {r.status_code}: {r.text[:300]}")
        art = r.json().get("artifact") or {}
        if note:
            art["note"] = note
        return art
    finally:
        if is_temp:
            with _suppress():
                os.remove(src)


async def download_artifact_async(
    client: Any,
    base_url: str,
    token: str,
    artifact_id: str,
    dest_path: Optional[str] = None,
    dest_dir: Optional[str] = None,
    max_bytes: int = 0,
    meta: Optional[dict] = None,
) -> dict:
    """Stream an artifact to disk (resumes ``.part`` files, verifies SHA-256). Returns meta + local_path."""
    base = base_url.rstrip("/")
    headers = auth_headers(token)
    if meta is None:
        r = await client.get(f"{base}/api/artifacts/{artifact_id}", headers=headers)
        if r.status_code != 200:
            raise TransferError(f"HTTP {r.status_code}: {r.text[:200]}")
        meta = r.json()
    size = int(meta.get("size_bytes") or 0)
    if max_bytes and size > max_bytes:
        raise TransferError(f"artifact is {size} B, over the {max_bytes} B limit")
    safe = sanitize_artifact_filename(meta.get("filename") or f"{artifact_id}.bin")
    if not dest_path:
        dest_path = os.path.join(dest_dir or tempfile.gettempdir(), f"{artifact_id}_{safe}")
    dest_path = os.path.abspath(os.path.expanduser(dest_path))
    expected = (meta.get("sha256") or "").lower()
    if os.path.isfile(dest_path) and expected and sha256_file(dest_path) == expected:
        return {**meta, "local_path": dest_path, "cached": True}
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    part = dest_path + ".part"
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if size and have > size:
        os.remove(part)
        have = 0
    req_headers = dict(headers)
    if have:
        req_headers["Range"] = f"bytes={have}-"
    async with client.stream("GET", f"{base}/api/artifacts/{artifact_id}/download", headers=req_headers) as resp:
        if resp.status_code == 200 and have:
            have = 0  # server ignored Range: restart
        elif resp.status_code not in (200, 206):
            body = await resp.aread()
            raise TransferError(f"HTTP {resp.status_code}: {body[:200]!r}")
        with open(part, "ab" if have else "wb") as f:
            async for block in resp.aiter_bytes(1024 * 1024):
                f.write(block)
    if expected and sha256_file(part) != expected:
        os.remove(part)
        raise TransferError("SHA-256 mismatch")
    os.replace(part, dest_path)
    return {**meta, "local_path": dest_path, "cached": False}


async def _async_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True


# ── sync (stdlib) ─────────────────────────────────────────────────────
def _request_sync(method: str, url: str, token: str, body: Optional[bytes] = None,
                  content_type: Optional[str] = None, timeout: int = 120,
                  extra_headers: Optional[dict] = None) -> tuple[int, bytes]:
    headers = {**auth_headers(token), "User-Agent": "agentloom-transfer"}
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def upload_file_sync(
    base_url: str,
    token: str,
    path: str,
    filename: Optional[str] = None,
    thread_id: Optional[str] = None,
    content_type: Optional[str] = None,
    chunk_size: int = CHUNK_SIZE,
    on_progress: Optional[ProgressCallback] = None,
) -> dict:
    src, default_name, is_temp, note = prepare_upload_source(path)
    try:
        size = os.path.getsize(src)
        name = sanitize_artifact_filename(filename or default_name)
        ctype = content_type or guess_type(name)
        base = base_url.rstrip("/")
        init = json.dumps({"filename": name, "size": size, "content_type": ctype, "thread_id": thread_id,
                           "sha256": sha256_file(src)}).encode("utf-8")
        code, raw = _request_sync("POST", f"{base}/api/uploads", token, init, "application/json")
        if code in (404, 405):
            if size > LEGACY_MAX_BYTES:
                raise TransferError("hub does not support chunked uploads and file is too large for legacy upload")
            import base64

            with open(src, "rb") as f:
                body = json.dumps({"filename": name, "content_base64": base64.b64encode(f.read()).decode("ascii"),
                                   "thread_id": thread_id, "content_type": ctype}).encode("utf-8")
            code, raw = _request_sync("POST", f"{base}/api/artifacts", token, body, "application/json")
            if code >= 400:
                raise TransferError(f"HTTP {code}: {raw[:300]!r}")
            art = json.loads(raw).get("artifact") or {}
            if note:
                art["note"] = note
            return art
        if code >= 400:
            raise TransferError(f"HTTP {code}: {raw[:300]!r}")
        info = json.loads(raw)
        upload_id = info["upload_id"]
        offset = int(info.get("received") or 0)
        step = int(info.get("chunk_size") or chunk_size) or chunk_size
        with open(src, "rb") as f:
            while offset < size:
                f.seek(offset)
                data = f.read(min(step, size - offset))
                for attempt in range(5):
                    try:
                        code, raw = _request_sync(
                            "PUT", f"{base}/api/uploads/{upload_id}?offset={offset}", token, data,
                            "application/octet-stream", timeout=300,
                        )
                    except Exception as exc:
                        if attempt == 4:
                            raise TransferError(f"chunk upload failed: {exc}") from exc
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    if code == 409:
                        _, st = _request_sync("GET", f"{base}/api/uploads/{upload_id}", token)
                        offset = int(json.loads(st).get("received") or 0)
                        break
                    if code >= 500 and attempt < 4:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    if code >= 400:
                        raise TransferError(f"HTTP {code}: {raw[:300]!r}")
                    offset = int(json.loads(raw).get("received") or offset + len(data))
                    break
                if on_progress:
                    on_progress(offset, size)
        code, raw = _request_sync("POST", f"{base}/api/uploads/{upload_id}/complete", token)
        if code >= 400:
            raise TransferError(f"HTTP {code}: {raw[:300]!r}")
        art = json.loads(raw).get("artifact") or {}
        if note:
            art["note"] = note
        return art
    finally:
        if is_temp:
            with _suppress():
                os.remove(src)


def download_artifact_sync(base_url: str, token: str, artifact_id: str, dest_path: str) -> dict:
    base = base_url.rstrip("/")
    code, raw = _request_sync("GET", f"{base}/api/artifacts/{urllib.parse.quote(artifact_id)}", token)
    if code != 200:
        raise TransferError(f"HTTP {code}: {raw[:200]!r}")
    meta = json.loads(raw)
    dest_path = os.path.abspath(os.path.expanduser(dest_path))
    if os.path.isdir(dest_path):
        dest_path = os.path.join(dest_path, sanitize_artifact_filename(meta.get("filename") or artifact_id))
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    part = dest_path + ".part"
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    headers = {**auth_headers(token), "User-Agent": "agentloom-transfer"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(f"{base}/api/artifacts/{urllib.parse.quote(artifact_id)}/download", headers=headers)
    with urllib.request.urlopen(req, timeout=600) as resp:
        mode = "ab" if (have and resp.status == 206) else "wb"
        with open(part, mode) as f:
            while True:
                block = resp.read(1024 * 1024)
                if not block:
                    break
                f.write(block)
    expected = (meta.get("sha256") or "").lower()
    actual = sha256_file(part)
    if expected and actual != expected:
        os.remove(part)
        raise TransferError("SHA-256 mismatch")
    os.replace(part, dest_path)
    return {**meta, "save_path": dest_path, "sha256_match": True, "size_bytes": os.path.getsize(dest_path)}
