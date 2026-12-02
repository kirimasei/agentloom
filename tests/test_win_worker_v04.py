"""Windows-compat worker pieces on v0.4: path matching, CLI argv rendering, npm shims, files node,
/command router, upload allowlist, effort hot-switch and the yolo policy switch."""

import asyncio
import os
import re
import sys
import zipfile

import httpx
import pytest

from agentloom import pathutil
from agentloom.procutil import render_cli_argv, resolve_argv, split_command, unwrap_npm_shim
from agentloom.protocol import ARTIFACT_ID_PATTERN, is_sensitive_artifact_path
from agentloom.worker.adapters.cli_exec import CLIExecAdapter
from agentloom.worker.adapters.file_ops import FileCommandRouter, FileOpsAdapter, decode_text_head, parse_commands
from agentloom.worker.claude import policy as policy_mod
from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.service import acquire_pid_file
from test_v4_features import ADMIN, Hub, Scripted, agent_msgs, claude_adapter, wait_for

H = {"X-Token": ADMIN}
PY = sys.executable


# ── pure helpers ─────────────────────────────────────────────────────────
def test_windows_path_helpers():
    assert pathutil.is_within(r"D:\Projects\a\b.txt", "D:\\", windows=True)
    assert pathutil.is_within(r"d:\projects\A", r"D:\Projects", windows=True)
    assert not pathutil.is_within(r"D:\Projects2\x", r"D:\Projects", windows=True)
    assert not pathutil.is_within(r"C:\Projects\x", r"D:\Projects", windows=True)
    assert pathutil.is_within("/srv/a", "/", windows=False)
    assert not pathutil.is_within("/srv/ab", "/srv/a", windows=False)


def test_policy_matches_windows_paths(monkeypatch):
    monkeypatch.setattr(pathutil, "IS_WINDOWS", True)
    assert policy_mod._path_matches(r"C:\Users\kirima\.ssh\id_rsa", "C:/Users/Kirima/.ssh/id_*")
    assert policy_mod._path_matches(r"C:\Users\kirima\.secrets\a\b", "C:/Users/kirima/.secrets")
    assert policy_mod._path_matches(r"D:\x\.claude\.credentials.json", "**/.credentials.json")
    assert not policy_mod._path_matches(r"D:\Projects\readme.md", "C:/Users/kirima/.secrets")
    # shell commands spelling the path with backslashes / another case are caught too
    monkeypatch.setattr(policy_mod, "_PATH_END", r"(?:[/\\\s'\";|&)]|$)")
    monkeypatch.setattr(policy_mod, "_RX_FLAGS", re.IGNORECASE)
    pol = ToolPolicy(deny_paths=["C:/Users/kirima/.secrets"], protected_write=[], ask_paths=[], ask_commands=[], deny_commands=[])
    assert pol.check_command(r"type C:\Users\Kirima\.secrets\tok.txt").action == "deny"
    assert pol.check_command(r"type D:\Projects\readme.md").action == "allow"


def test_windows_sensitive_artifact_paths():
    assert is_sensitive_artifact_path(r"C:\Users\kirima\.agentloom-worker\worker.token")
    assert is_sensitive_artifact_path(r"C:\Users\kirima\AppData\Roaming\Microsoft\Credentials\ABC")
    assert is_sensitive_artifact_path(r"C:\Users\kirima\.aws\config")
    assert is_sensitive_artifact_path(r"D:\Projects\agentloom\README.md") is None


def test_split_and_render_cli_argv(tmp_path):
    assert split_command(r'"C:\Program Files\nodejs\node.exe" D:\tools\a.js -p {prompt}', windows=True) == [
        r"C:\Program Files\nodejs\node.exe", r"D:\tools\a.js", "-p", "{prompt}"
    ]
    shim = tmp_path / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    shim.chmod(0o755)
    prompt = 'line1\nline2 & del /q * %PATH% ^"x"'
    argv, stdin = render_cli_argv([str(shim), "exec", "{prompt}"], prompt, windows=True, stdin_template=[str(shim), "exec", "-"])
    assert argv == [str(shim), "exec", "-"] and stdin == prompt
    argv, stdin = render_cli_argv([str(shim), "-p", "{prompt}"], prompt, windows=True)
    assert argv == [str(shim), "-p"] and stdin == prompt
    argv, stdin = render_cli_argv([str(shim), "-p", "{prompt}"], prompt, windows=False)
    assert argv[-1] == prompt and stdin is None
    argv, stdin = render_cli_argv(["tool.exe", "{prompt}"], "x" * 30000, windows=True)
    assert argv == ["tool.exe"] and stdin
    argv, stdin = render_cli_argv([str(shim), "{prompt}"], "hi", windows=True, prompt_via="arg")
    assert argv[-1] == "hi" and stdin is None


def test_npm_shim_is_unwrapped_to_node(tmp_path):
    npm = tmp_path / "npm"
    script = npm / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("// cli", encoding="utf-8")
    (npm / "node.exe").write_text("", encoding="utf-8")
    shim = npm / "claude.cmd"
    shim.write_text(
        '@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\nCALL :find_dp0\r\n'
        'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
        '"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    assert unwrap_npm_shim(str(shim)) == [str(npm / "node.exe"), str(script)]
    argv = resolve_argv([str(shim), "-p", "--append-system-prompt", "line1\nline2"], windows=True)
    assert argv[:2] == [str(npm / "node.exe"), str(script)] and argv[-1] == "line1\nline2"
    other = tmp_path / "tool.cmd"
    other.write_text("@echo hi\r\n", encoding="utf-8")
    other.chmod(0o755)
    assert resolve_argv([str(other), "a"], windows=True)[1:4] == ["/d", "/s", "/c"]


def test_decode_text_head_and_parse_commands():
    assert decode_text_head("中文内容".encode("gbk")) == "中文内容"
    assert decode_text_head("UTF16文本".encode("utf-16")) == "UTF16文本"
    cut = "你好世界".encode("utf-8")[:-1]  # last char cut mid-sequence
    assert decode_text_head(cut) == "你好世"
    assert decode_text_head(b"\x00\x01\x02") is None
    content = "@win-local ls D:\\Projects\n```\nget secret\n```\n@win-local /get D:\\a.txt | b.txt\nthanks"
    assert parse_commands(content, require_slash=False) == [("ls", "D:\\Projects"), ("get", "D:\\a.txt | b.txt")]
    assert parse_commands(content, require_slash=True) == [("get", "D:\\a.txt | b.txt")]


@pytest.mark.asyncio
async def test_cli_adapter_incremental_utf8_and_stdin(tmp_path):
    code = (
        "import sys,time\n"
        "data=sys.stdin.read().encode('utf-8')\n"
        "for x in data:\n"
        "    sys.stdout.buffer.write(bytes([x])); sys.stdout.buffer.flush(); time.sleep(0.002)\n"
    )
    script = tmp_path / "echo_bytes.py"
    script.write_text(code, encoding="utf-8")
    adapter = CLIExecAdapter(command=f'"{PY}" "{script}" {{prompt}}', prompt_via="stdin", timeout=30)
    chunks: list[str] = []

    async def on_chunk(t):
        chunks.append(t)

    out = await adapter.invoke("中文\n第二行", "t", "s", {}, on_chunk=on_chunk)
    assert out == "中文\n第二行" and "\ufffd" not in "".join(chunks)


async def test_cli_adapter_missing_executable_reports_error(tmp_path):
    adapter = CLIExecAdapter(command=f'"{tmp_path / "no-such-tool.exe"}" {{prompt}}', timeout=10)
    out = await adapter.invoke("hi", "t", "s", {})
    assert out.startswith("[CLI 执行错误]")


async def test_cli_adapter_total_timeout_stops_process_tree(tmp_path):
    script = tmp_path / "spawner.py"
    script.write_text(
        "import subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    adapter = CLIExecAdapter(command=f'"{PY}" "{script}" {{prompt}}', prompt_via="stdin", timeout=2)
    out = await adapter.invoke("x", "t", "s", {})
    assert "已中止" in out
    child_pid = int(out.split()[0])
    for _ in range(100):
        if not _sleeper_alive(child_pid):
            break
        await asyncio.sleep(0.1)
    assert not _sleeper_alive(child_pid)


def _sleeper_alive(pid: int) -> bool:
    """Is the grandchild ``python -c "...time.sleep(60)"`` still running (ignoring zombies and reused PIDs)?"""
    if sys.platform.startswith("win"):
        import subprocess

        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    if not os.path.isdir("/proc"):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            if f.read().split(")")[-1].split()[0] == "Z":
                return False
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"time.sleep(60)" in f.read()
    except FileNotFoundError:
        return False


def test_zip_directory_skips_secrets_and_enforces_limits(tmp_path):
    from agentloom.transfer import TransferError, zip_directory

    src = tmp_path / "proj"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (src / "main.py").write_text("print(1)", encoding="utf-8")
    (src / "worker.token").write_text("secret", encoding="utf-8")
    zpath, count, skipped = zip_directory(str(src))
    try:
        names = zipfile.ZipFile(zpath).namelist()
        assert count == 1 and [n.replace("\\", "/") for n in names] == ["proj/main.py"]
        assert any("worker.token" in s for s in skipped)
    finally:
        os.remove(zpath)

    big = tmp_path / "big"
    big.mkdir()
    (big / "rand.bin").write_bytes(os.urandom(300 * 1024))
    dest = tmp_path / "out.zip"
    with pytest.raises(TransferError, match="exceeds"):
        zip_directory(str(big), str(dest), max_bytes=100 * 1024)
    assert not dest.exists()
    with pytest.raises(TransferError, match="more than"):
        zip_directory(str(_many_files(tmp_path / "many", 3)), str(dest), max_files=2)
    assert not dest.exists()


def _many_files(path, n):
    path.mkdir()
    for i in range(n):
        (path / f"f{i}.txt").write_text(str(i), encoding="utf-8")
    return path


def test_files_adapter_requires_roots():
    with pytest.raises(ValueError):
        FileOpsAdapter([])


def test_worker_cli_accepts_artifact_outbox_dir(tmp_path):
    from agentloom.cli import build_parser

    args = build_parser().parse_args(
        ["worker", "--name", "w", "--server", "ws://127.0.0.1:1/ws", "--adapter", "echo",
         "--artifact-outbox-dir", str(tmp_path / "out")]
    )
    assert args.artifact_outbox_dir == str(tmp_path / "out")


def test_pid_file(tmp_path):
    p = tmp_path / "w.pid"
    acquire_pid_file(str(p))
    p.write_text(str(os.getppid()))
    with pytest.raises(SystemExit):
        acquire_pid_file(str(p))
    p.write_text("999999")
    acquire_pid_file(str(p))
    assert p.read_text() == str(os.getpid())


# ── files node + upload allowlist ────────────────────────────────────────
@pytest.mark.asyncio
async def test_files_node_end_to_end(tmp_path):
    share = tmp_path / "share"
    (share / "proj" / "docs").mkdir(parents=True)
    (share / "proj" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (share / "proj" / ".env").write_text("SECRET=1", encoding="utf-8")
    (share / "proj" / "docs" / "报告.md").write_text("# 报告\n" + "内容" * 50, encoding="utf-8")
    (share / ".credentials.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    async with Hub(tmp_path) as hub:
        files = FileOpsAdapter([str(share)])
        w = await hub.worker("win-local", files, upload_roots=[str(share)])
        async with httpx.AsyncClient(timeout=30) as c:
            meta = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["win-local"]["meta"]
            assert meta["file_roots"] == [os.path.realpath(share)] and "fs" in meta["adapter_caps"]["features"]

            async def ask(text, tid=None):
                body = {"sender": "me", "role": "human", "content": text, "wait_for_reply": True, "timeout": 30}
                if tid:
                    body["thread_id"] = tid
                r = await c.post(f"{hub.base}/api/send", headers=H, json=body)
                return r.json()["replies"][0]["content"], r.json()["thread_id"]

            out, tid = await ask("@win-local ls")
            assert "proj/" in out and "🔒 .credentials.json" in out
            out, _ = await ask("@win-local find 报告 in proj", tid)
            assert "报告.md" in out
            out, _ = await ask("@win-local cat proj/docs/报告.md 20", tid)
            assert "# 报告" in out and "截断" in out
            out, _ = await ask("@win-local cat .credentials.json", tid)
            assert "凭证" in out or "禁止" in out
            out, _ = await ask(f"@win-local get {outside}", tid)
            assert "ARTIFACT_UPLOAD" not in out and ARTIFACT_ID_PATTERN.search(out) is None
            out, _ = await ask("@win-local get proj | proj.zip", tid)
            m = ARTIFACT_ID_PATTERN.search(out)
            assert m, out
            dl = await c.get(f"{hub.base}/api/artifacts/{m.group(1)}/download", headers=H)
            zp = tmp_path / "got.zip"
            zp.write_bytes(dl.content)
            names = sorted(zipfile.ZipFile(zp).namelist())
            assert any(n.endswith("main.py") for n in names) and not any(n.endswith(".env") for n in names)

            # web file panel works for the files node
            r = await c.get(f"{hub.base}/api/threads/{tid}/fs", headers=H, params={"agent": "win-local", "path": ""})
            assert r.status_code == 200, r.text
            listing = r.json().get("result", r.json())
            assert any(e["name"] == "proj" for e in listing["entries"])

            # upload allowlist also guards directives produced by any adapter
            reply, receipts = await w._process_upload_directives(f"[[ARTIFACT_UPLOAD: {outside}]]", tid)
            assert "outside authorized directories" in reply


@pytest.mark.asyncio
async def test_file_command_router_in_front_of_claude(tmp_path):
    root = tmp_path / "share"
    root.mkdir()
    (root / "a.txt").write_text("hello", encoding="utf-8")
    async with Hub(tmp_path) as hub:
        inner = claude_adapter(tmp_path)
        router = FileCommandRouter(inner, [str(root)])
        await hub.worker("cc", router)
        assert inner.node_name == "cc"  # runner wiring reached the wrapped adapter
        async with httpx.AsyncClient(timeout=30) as c:
            caps = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]["meta"]["adapter_caps"]
            assert "approvals" in caps["features"] and "fs" in caps["features"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc /ls", "wait_for_reply": True, "timeout": 30})
            assert "a.txt" in r.json()["replies"][0]["content"]
            tid = r.json()["thread_id"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc ls means list", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert r.json()["replies"][0]["content"].startswith("echo[")
        await inner.close()


# ── settings hot switch + yolo policy ────────────────────────────────────
@pytest.mark.asyncio
async def test_effort_switch_restarts_session_immediately(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc WHOAMI", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            first = r.json()["replies"][0]["content"]
            assert first.startswith("effort=|pid=")

            # idle: the new flags are live right away (pre-warmed with --resume), before any new message
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"effort": "high"}})

            async def restarted():
                s = adapter.sessions.get(tid)
                return s is not None and s.alive and s.spec.effort == "high" and s

            sess = await wait_for(restarted)
            pid = sess.proc.pid if getattr(sess, "proc", None) else None
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc WHOAMI", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            second = r.json()["replies"][0]["content"]
            assert second.startswith("effort=high|")
            if pid:
                assert second.endswith(f"pid={pid}"), "no second restart on the next message"

            # busy: change effort mid-turn -> applied right after the turn ends
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc SLOW", "thread_id": tid})

            async def working():
                ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]
                return (ag.get("working") or {}).get("preview")

            await wait_for(working)
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"effort": "max"}})
            await asyncio.sleep(0.5)
            assert adapter.sessions[tid].spec.effort == "high", "must not restart in the middle of a turn"
            await c.post(f"{hub.base}/api/threads/{tid}/interrupt", headers=H, json={})

            async def max_live():
                s = adapter.sessions.get(tid)
                return s is not None and s.alive and s.spec.effort == "max"

            await wait_for(max_live, timeout=20)
        await adapter.close()


@pytest.mark.asyncio
async def test_yolo_policy_allow_auto_approves_forced_asks(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)  # yolo_policy defaults to "allow" (user decision 1A)
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc hi", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"permission_mode": "yolo"}})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:systemctl restart caddy", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            reply = r.json()["replies"][0]
            assert reply["content"] == "tool ok"
            audit = reply["meta"]["audit"]
            assert audit[0]["tool"] == "Bash" and "systemctl restart caddy" in audit[0]["summary"] and audit[0]["reason"]
            pend = (await c.get(f"{hub.base}/api/approvals?status=pending&thread_id={tid}", headers=H)).json()["approvals"]
            assert not pend
            # stored with the message (durable audit record in the thread)
            msgs = await agent_msgs(c, hub.base, tid, "cc")
            assert msgs[-1]["meta"]["audit"][0]["tool"] == "Bash"
            # hard deny rules still apply in yolo + allow
            home_secret = os.path.join(os.path.expanduser("~"), ".secrets", "x.txt")
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": f"@cc READ:{home_secret}", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert r.json()["replies"][0]["content"] == "read blocked"
        await adapter.close()



@pytest.mark.asyncio
async def test_yolo_policy_ask_keeps_forced_asks_for_humans(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path, yolo_policy="ask")
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc hi", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"permission_mode": "yolo"}})
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:systemctl restart caddy", "thread_id": tid})

            async def pending():
                return (await c.get(f"{hub.base}/api/approvals?status=pending&thread_id={tid}", headers=H)).json()["approvals"]

            apr = (await wait_for(pending))[0]
            assert apr["payload"]["reason"]
            await c.post(f"{hub.base}/api/approvals/{apr['id']}/decide", headers=H, json={"decision": "deny", "note": "no"})
        await adapter.close()


@pytest.mark.asyncio
async def test_node_defaults_precedence_live_push_and_persistence(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            op = (await c.post(f"{hub.base}/api/tokens", headers=H, json={"name": "op", "role": "operator"})).json()["token"]
            r = await c.put(f"{hub.base}/api/agents/cc/defaults", headers={"X-Token": op}, json={"effort": "low"})
            assert r.status_code == 403
            r = await c.put(f"{hub.base}/api/agents/cc/defaults", headers=H, json={"model": "haiku", "effort": "high"})
            assert r.status_code == 200 and r.json()["defaults"] == {"model": "haiku", "effort": "high"}
            ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]
            assert ag["node_defaults"] == {"model": "haiku", "effort": "high"}

            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc WHOAMI", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            assert r.json()["replies"][0]["content"].startswith("effort=high|")
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc model?", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert r.json()["replies"][0]["content"].startswith("echo[haiku|")

            # changing a node default is pushed to the live session of this (recent) thread
            await c.put(f"{hub.base}/api/agents/cc/defaults", headers=H, json={"effort": "max"})

            async def bumped():
                sess = adapter.sessions.get(tid)
                return sess is not None and sess.alive and sess.spec.effort == "max"

            await wait_for(bumped, timeout=20)
            # a thread-level setting still wins over the node default
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"effort": "low"}})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc WHOAMI", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert r.json()["replies"][0]["content"].startswith("effort=low|")
            # "" removes a default
            r = await c.put(f"{hub.base}/api/agents/cc/defaults", headers=H, json={"model": ""})
            assert r.json()["defaults"] == {"effort": "max"}
        await adapter.close()

    async with Hub(tmp_path) as hub2:
        await hub2.worker("cc", Scripted())
        async with httpx.AsyncClient(timeout=30) as c:
            ag = (await c.get(f"{hub2.base}/api/agents", headers=H)).json()["cc"]
            assert ag["node_defaults"] == {"effort": "max"}
