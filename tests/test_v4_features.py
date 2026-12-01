"""End-to-end tests for protocol v4: Claude sessions, approvals, interrupt, settings,
chunked transfers, shared memory, hop guard and oversized replies."""

import asyncio
import hashlib
import json
import os
import socket
import sys

import httpx
import pytest
import uvicorn
import websockets

from agentloom.hub.app import create_app
from agentloom.hub.config import HubConfig
from agentloom.transfer import download_artifact_async, upload_file_async
from agentloom.worker.adapters import BaseAdapter
from agentloom.worker.adapters.claude_code import ClaudeCodeAdapter
from agentloom.worker.runner import WorkerRunner

FAKE = os.path.join(os.path.dirname(__file__), "fake_claude.py")
ADMIN = "v4-admin"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Scripted(BaseAdapter):
    adapter_name = "scripted"

    def __init__(self):
        self.replies: list[str] = []
        self.seen: list[dict] = []

    async def invoke(self, prompt, thread_id, sender, raw_msg, on_chunk=None):
        self.seen.append(raw_msg)
        return self.replies.pop(0) if self.replies else f"ok:{raw_msg.get('content')}"


class Hub:
    def __init__(self, tmp_path, **cfg_kw):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.ws = f"ws://127.0.0.1:{self.port}/ws"
        self.cfg = HubConfig(data_dir=str(tmp_path / "hub"), admin_token=ADMIN, **cfg_kw)
        self.server = uvicorn.Server(uvicorn.Config(create_app(self.cfg), host="127.0.0.1", port=self.port, log_level="warning"))
        self.workers: list[WorkerRunner] = []
        self.tasks: list[asyncio.Task] = []

    async def __aenter__(self):
        self.tasks.append(asyncio.create_task(self.server.serve()))
        async with httpx.AsyncClient() as c:
            for _ in range(50):
                try:
                    if (await c.get(f"{self.base}/health")).status_code == 200:
                        return self
                except Exception:
                    pass
                await asyncio.sleep(0.1)
        raise RuntimeError("hub did not start")

    async def __aexit__(self, *exc):
        for w in self.workers:
            w.stop()
            if w.ws:
                await w.ws.close()
        await asyncio.sleep(0.2)
        self.server.should_exit = True
        for t in self.tasks:
            try:
                await asyncio.wait_for(t, timeout=10)
            except Exception:
                t.cancel()

    async def worker(self, name, adapter, **kw):
        w = WorkerRunner(name=name, server_url=self.ws, token=ADMIN, adapter=adapter, **kw)
        self.workers.append(w)
        self.tasks.append(asyncio.create_task(w.connect(register_signals=False)))
        async with httpx.AsyncClient() as c:
            for _ in range(80):
                ag = (await c.get(f"{self.base}/api/agents", headers={"X-Token": ADMIN})).json()
                if ag.get(name, {}).get("online"):
                    return w
                await asyncio.sleep(0.1)
        raise RuntimeError(f"worker {name} not online")


def claude_adapter(tmp_path, **kw):
    wrapper = tmp_path / "claude"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    wrapper.chmod(0o755)
    return ClaudeCodeAdapter(
        claude_bin=str(wrapper), workdir=str(tmp_path / "work"), state_dir=str(tmp_path / "state"), **kw
    )


async def wait_for(fn, timeout=15.0, interval=0.1):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        res = await fn()
        if res:
            return res
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(interval)


async def agent_msgs(c, base, tid, sender):
    d = (await c.get(f"{base}/api/threads/{tid}", headers={"X-Token": ADMIN})).json()
    return [m for m in d["messages"] if m["sender"] == sender]


@pytest.mark.asyncio
async def test_claude_worker_approvals_settings_interrupt(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter)
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=30) as c, websockets.connect(hub.ws) as ui:
            await ui.send(json.dumps({"type": "register", "agent_name": "web-ui", "role": "human", "token": ADMIN}))
            await ui.recv()

            # capabilities advertised
            caps = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]["meta"]["adapter_caps"]
            assert "approvals" in caps["features"] and any(m["id"] == "yolo" for m in caps["permission_modes"])

            # 1. plain message streams run events and stores meta
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc hello", "wait_for_reply": True, "timeout": 30})
            reply = r.json()["replies"][0]
            tid = r.json()["thread_id"]
            assert reply["content"] == "echo[fake-model|default]: [来自 me 的消息]\n@cc hello"
            assert reply["meta"]["session_id"] and reply["meta"]["ok"] is True
            kinds = set()
            while True:
                try:
                    ev = json.loads(await asyncio.wait_for(ui.recv(), timeout=0.5))
                except asyncio.TimeoutError:
                    break
                if ev["type"] == "run_event":
                    kinds.add(ev["event"]["kind"])
            assert {"text", "session", "result"} <= kinds

            # 2. tool call -> approval card -> allow_always
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:ls -la", "thread_id": tid})

            async def pending():
                a = (await c.get(f"{hub.base}/api/approvals?status=pending&thread_id={tid}", headers=H)).json()["approvals"]
                return a

            apr = (await wait_for(pending))[0]
            assert apr["payload"]["kind"] == "tool" and apr["payload"]["tool_name"] == "Bash"
            assert "allow_always" in apr["payload"]["options"]
            d = await c.post(f"{hub.base}/api/approvals/{apr['id']}/decide", headers=H, json={"decision": "allow_always"})
            assert d.status_code == 200

            async def tool_reply():
                m = await agent_msgs(c, hub.base, tid, "cc")
                return m[-1] if len(m) >= 2 else None

            m2 = await wait_for(tool_reply)
            assert m2["content"] == "tool ok"
            assert any(it.get("type") == "tool" and it.get("ok") for it in m2["meta"]["timeline"])
            state = json.load(open(tmp_path / "state" / "threads.json"))[tid]
            assert not state.get("rules"), "CLI prefix-wildcard suggestions must not be persisted"
            assert ["Bash", "cmd", "ls -la"] in state["host_rules"]

            # 2b. the exact same command is now approved by the host without asking
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:ls -la", "thread_id": tid})
            m2b = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 3))
            assert m2b["content"] == "tool ok" and not await pending()

            # 3. deny
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:rm x", "thread_id": tid})
            apr = (await wait_for(pending))[0]
            await c.post(f"{hub.base}/api/approvals/{apr['id']}/decide", headers=H, json={"decision": "deny", "note": "no"})
            m3 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 4))
            assert m3["content"] == "tool blocked"

            # 4. policy hard deny never reaches the humans
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc READ:~/.secrets/token.txt", "thread_id": tid})
            m4 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 5))
            assert m4["content"] == "read blocked"
            assert not await pending()

            # 5. per-thread settings: model + yolo (no approval needed)
            s = await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "cc", "settings": {"model": "opus", "permission_mode": "yolo"}})
            assert s.status_code == 200
            got = (await c.get(f"{hub.base}/api/threads/{tid}/settings", headers=H)).json()
            assert got["settings"]["cc"]["model"] == "opus" and "cc" in got["agent_caps"]
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc TOOL:whoami", "thread_id": tid})
            m5 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 6))
            assert m5["content"] == "tool ok"
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc which model", "thread_id": tid})
            m6 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 7))
            assert m6["content"].startswith("echo[opus|default]")

            # 6. interrupt a long run
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc SLOW", "thread_id": tid})

            async def working():
                ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]
                return (ag.get("working") or {}).get("preview")

            await wait_for(working)
            r = await c.post(f"{hub.base}/api/threads/{tid}/interrupt", headers=H, json={})
            assert r.json()["agents"] == ["cc"]
            m7 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 8))
            assert m7["content"].endswith("[已中断]") and m7["content"].startswith("0 1")
            assert m7["meta"]["interrupted"] is True

            # 7. session reset -> next run starts a new session id
            old_sid = m6["meta"]["session_id"]
            await c.post(f"{hub.base}/api/threads/{tid}/reset_session", headers=H, json={"agent": "cc"})
            await asyncio.sleep(0.5)
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc fresh", "thread_id": tid})
            m8 = await wait_for(lambda: _nth(c, hub.base, tid, "cc", 9))
            assert m8["meta"]["session_id"] != old_sid
        await adapter.close()


async def _nth(c, base, tid, sender, n):
    m = await agent_msgs(c, base, tid, sender)
    return m[n - 1] if len(m) >= n else None


@pytest.mark.asyncio
async def test_chunked_upload_resume_download(tmp_path):
    async with Hub(tmp_path, upload_chunk_mb=1) as hub:
        src = tmp_path / "big.bin"
        data = os.urandom(3 * 1024 * 1024 + 777)
        src.write_bytes(data)
        progress = []
        async with httpx.AsyncClient(timeout=60) as c:
            art = await upload_file_async(c, hub.base, ADMIN, str(src), on_progress=lambda d, t: progress.append(d))
            assert art["size_bytes"] == len(data) and art["sha256"] == hashlib.sha256(data).hexdigest()
            assert len(progress) == 4
            # partial download then resume via Range
            dest = tmp_path / "out.bin"
            (tmp_path / "out.bin.part").write_bytes(data[:1000])
            info = await download_artifact_async(c, hub.base, ADMIN, art["id"], dest_path=str(dest))
            assert dest.read_bytes() == data and not info["cached"]
            info2 = await download_artifact_async(c, hub.base, ADMIN, art["id"], dest_path=str(dest))
            assert info2["cached"]
            # directory upload is zipped, secrets skipped
            d = tmp_path / "proj"
            (d / "sub").mkdir(parents=True)
            (d / "a.txt").write_text("a")
            (d / "sub" / "b.txt").write_text("b")
            (d / ".env").write_text("SECRET=1")
            zart = await upload_file_async(c, hub.base, ADMIN, str(d))
            assert zart["filename"] == "proj.zip" and "跳过 1" in zart["note"]
            # out-of-order chunk is rejected with 409 and current offset
            init = (await c.post(f"{hub.base}/api/uploads", headers={"X-Token": ADMIN}, json={"filename": "x", "size": 10})).json()
            r = await c.put(f"{hub.base}/api/uploads/{init['upload_id']}?offset=5", headers={"X-Token": ADMIN}, content=b"12345")
            assert r.status_code == 409
            # inline preview only for safe types
            txt = tmp_path / "note.txt"
            txt.write_text("hello")
            tart = await upload_file_async(c, hub.base, ADMIN, str(txt))
            r = await c.get(f"{hub.base}/api/artifacts/{tart['id']}/download?inline=1", headers={"X-Token": ADMIN})
            assert r.headers["content-type"].startswith("text/plain") and "inline" in r.headers["content-disposition"]
            html = tmp_path / "x.html"
            html.write_text("<script>alert(1)</script>")
            hart = await upload_file_async(c, hub.base, ADMIN, str(html))
            r = await c.get(f"{hub.base}/api/artifacts/{hart['id']}/download?inline=1", headers={"X-Token": ADMIN})
            assert r.headers["content-type"].startswith("text/plain")  # HTML is shown as source, never rendered
            assert "sandbox" in r.headers["content-security-policy"]
            # delete
            r = await c.delete(f"{hub.base}/api/artifacts/{hart['id']}", headers={"X-Token": ADMIN})
            assert r.status_code == 200
            r = await c.get(f"{hub.base}/api/artifacts/{hart['id']}", headers={"X-Token": ADMIN})
            assert r.status_code == 404


@pytest.mark.asyncio
async def test_memory_directives_injection_and_api(tmp_path):
    async with Hub(tmp_path) as hub:
        bot = Scripted()
        bot.replies = ["Noted.\n[[MEMORY: project:alpha | deploy rule]]\nAlways deploy with blue-green.\n[[/MEMORY]]"]
        await hub.worker("mem-bot", bot)
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@mem-bot remember", "wait_for_reply": True, "timeout": 15})
            tid = r.json()["thread_id"]
            content = r.json()["replies"][0]["content"]
            assert "🧠 已记住（project:alpha）：deploy rule" in content and "[[MEMORY" not in content
            mems = await wait_for(lambda: _mems(c, hub.base, "blue-green"))
            assert mems[0]["scope"] == "project:alpha" and mems[0]["created_by"] == "mem-bot"
            # project setting makes the memory flow into the next task
            await c.put(f"{hub.base}/api/threads/{tid}/settings", headers=H, json={"agent": "", "settings": {"project": "alpha"}})
            await c.post(f"{hub.base}/api/memories", headers=H, json={"scope": "global", "title": "tz", "content": "User timezone is UTC+8"})
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@mem-bot next", "thread_id": tid, "wait_for_reply": True, "timeout": 15})
            injected = {m["title"] for m in bot.seen[-1]["memories"]}
            assert {"deploy rule", "tz"} <= injected
            # search + delete
            found = (await c.get(f"{hub.base}/api/memories?q=timezone", headers=H)).json()["memories"]
            assert len(found) == 1
            assert (await c.delete(f"{hub.base}/api/memories/{found[0]['id']}", headers=H)).status_code == 200
            # message search
            res = (await c.get(f"{hub.base}/api/search?q=remember", headers=H)).json()["results"]
            assert res and res[0]["thread_id"] == tid


async def _mems(c, base, q):
    return (await c.get(f"{base}/api/memories?q={q}", headers={"X-Token": ADMIN})).json()["memories"]


@pytest.mark.asyncio
async def test_agent_hop_guard_and_human_reset(tmp_path):
    async with Hub(tmp_path, max_agent_hops=3) as hub:
        a, b = Scripted(), Scripted()
        a.replies = ["@bot-b ping"] * 10
        b.replies = ["@bot-a pong"] * 10
        await hub.worker("bot-a", a)
        await hub.worker("bot-b", b)
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot-a start"})
            tid = r.json()["thread_id"]

            async def stopped():
                d = (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()
                return d if any("接力上限" in m["content"] for m in d["messages"]) else None

            d = await wait_for(stopped)
            agent_count = len([m for m in d["messages"] if m["role"] == "agent"])
            assert agent_count == 4  # first reply + 3 hand-offs
            await asyncio.sleep(0.5)
            d2 = (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()
            assert len([m for m in d2["messages"] if m["role"] == "agent"]) == agent_count
            assert d2["max_rounds"] == 0 and not d2["is_closed"]


@pytest.mark.asyncio
async def test_oversized_reply_becomes_artifact(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter, max_inline_reply=100000)
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc BIG", "wait_for_reply": True, "timeout": 30})
            reply = r.json()["replies"][0]["content"]
            assert "完整内容已作为附件上传" in reply and len(reply) < 30000
            tid = r.json()["thread_id"]
            arts = (await c.get(f"{hub.base}/api/artifacts?thread_id={tid}", headers=H)).json()["artifacts"]
            assert arts and arts[0]["size_bytes"] == 300000
        await adapter.close()


@pytest.mark.asyncio
async def test_lazy_message_tail_and_pagination(tmp_path):
    async with Hub(tmp_path, memory_tail=20) as hub:
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "msg 0"})
            tid = r.json()["thread_id"]
            for i in range(1, 60):
                await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": f"msg {i}", "thread_id": tid})
            t = hub.server.config.app.state.hub.threads[tid]
            assert len(t.messages) == 20 and t.message_count == 60
            d = (await c.get(f"{hub.base}/api/threads/{tid}?limit=50", headers=H)).json()
            assert [m["content"] for m in d["messages"]][0] == "msg 10" and d["has_more"]
            older = (await c.get(f"{hub.base}/api/threads/{tid}?limit=5&before={d['messages'][0]['id']}", headers=H)).json()
            assert [m["content"] for m in older["messages"]] == [f"msg {i}" for i in range(5, 10)]
            since = (await c.get(f"{hub.base}/api/threads/{tid}?since_index=3", headers=H)).json()
            assert since["messages"][0]["content"] == "msg 3" and len(since["messages"]) == 57
            assert (await c.delete(f"{hub.base}/api/threads/{tid}", headers=H)).status_code == 200
            assert (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).status_code == 404


@pytest.mark.asyncio
async def test_workspace_file_panel_relay(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        work = tmp_path / "work"
        (work / "pkg").mkdir(parents=True)
        (work / "pkg" / "mod.py").write_text("x = 1\n")
        await hub.worker("cc", adapter)
        H = {"X-Token": ADMIN}
        async with httpx.AsyncClient(timeout=30) as c:
            tid = (await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "hello"})).json()["thread_id"]
            ls = await c.get(f"{hub.base}/api/threads/{tid}/fs", headers=H, params={"agent": "cc", "op": "list", "path": ""})
            assert ls.status_code == 200 and ls.json()["entries"][0]["name"] == "pkg"
            rd = (await c.get(f"{hub.base}/api/threads/{tid}/fs", headers=H, params={"agent": "cc", "op": "read", "path": "pkg/mod.py"})).json()
            assert rd["content"] == "x = 1\n"
            wr = await c.put(f"{hub.base}/api/threads/{tid}/fs", headers=H, json={"agent": "cc", "path": "pkg/mod.py", "content": "x = 2\n", "expected_mtime": rd["mtime"]})
            assert wr.status_code == 200 and (work / "pkg" / "mod.py").read_text() == "x = 2\n"
            stale = await c.put(f"{hub.base}/api/threads/{tid}/fs", headers=H, json={"agent": "cc", "path": "pkg/mod.py", "content": "x", "expected_mtime": rd["mtime"]})
            assert stale.status_code == 400 and "已被修改" in stale.json()["detail"]
            esc = await c.get(f"{hub.base}/api/threads/{tid}/fs", headers=H, params={"agent": "cc", "op": "read", "path": "/etc/passwd"})
            assert esc.status_code == 400
            ex = await c.post(f"{hub.base}/api/threads/{tid}/fs/export", headers=H, json={"agent": "cc", "path": "pkg/mod.py"})
            art = ex.json()["artifact"]
            assert art["size_bytes"] == 6 and art["thread_id"] == tid
            # operators may read but not write
            op_tok = (await c.post(f"{hub.base}/api/tokens", headers=H, json={"name": "op", "role": "operator", "allowed_agents": ["*"]})).json()["token"]
            r = await c.get(f"{hub.base}/api/threads/{tid}/fs", headers={"X-Token": op_tok}, params={"agent": "cc", "op": "list"})
            assert r.status_code == 200
            r = await c.put(f"{hub.base}/api/threads/{tid}/fs", headers={"X-Token": op_tok}, json={"agent": "cc", "path": "pkg/mod.py", "content": "hack"})
            assert r.status_code == 403
        await adapter.close()
