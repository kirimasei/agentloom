"""Codex adapter over a fake ``codex app-server`` (tests/fake_codex.py, codex-cli 0.173.0 wire format)."""

import asyncio
import json
import os

import httpx
import pytest

from agentloom.worker.adapters import RunContext
from agentloom.worker.adapters.codex_app import CodexAdapter, rate_limit_info, usage_from_breakdown
from agentloom.worker.codex.appserver import AppServer, RpcError
from fakebin import make_fake_cli
from test_v4_features import ADMIN, Hub, agent_msgs, wait_for

FAKE = os.path.join(os.path.dirname(__file__), "fake_codex.py")
H = {"X-Token": ADMIN}


def codex_adapter(tmp_path, **kw):
    kw.setdefault("codex_home", str(tmp_path / "codex-home"))
    return CodexAdapter(
        codex_bin=make_fake_cli(tmp_path, "codex", FAKE),
        workdir=str(tmp_path / "work"),
        state_dir=str(tmp_path / "state"),
        **kw,
    )


def requests_log(tmp_path):
    path = tmp_path / "codex-home" / "requests.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class Collector:
    def __init__(self):
        self.events = []
        self.usage = []
        self.approvals = []
        self.answer = {"decision": "allow_once"}

    async def emit(self, ev):
        self.events.append(ev)

    async def on_usage(self, ev):
        self.usage.append(ev)

    async def approver(self, thread_id, payload):
        self.approvals.append(payload)
        return self.answer

    def kinds(self):
        return [e["kind"] for e in self.events]


def ctx_for(col, content, thread_id="t1", settings=None, recent=None):
    raw = {"recent_messages": recent or []}
    return RunContext(run_id="r1", thread_id=thread_id, sender="me", content=content, prompt="", raw_msg=raw,
                      settings=settings or {}, emit=col.emit)


def wire(adapter, col):
    adapter.node_name = "cx"
    adapter.usage_handler = col.on_usage
    adapter.approver = col.approver


# ── pure mapping ─────────────────────────────────────────────────────────
def test_rate_limit_and_usage_mapping():
    info = rate_limit_info({
        "primary": {"usedPercent": 42.0, "windowDurationMins": 300, "resetsAt": 200},
        "secondary": {"usedPercent": 7.5, "windowDurationMins": 10080, "resetsAt": 100},
        "planType": "plus", "rateLimitReachedType": None,
    })
    assert info["unifiedWindows"] == {"five_hour": {"utilization": 0.42, "resetsAt": 200},
                                      "seven_day": {"utilization": 0.075, "resetsAt": 100}}
    assert info["status"] == "allowed" and info["resetsAt"] == 100
    assert rate_limit_info({"primary": {"usedPercent": 100, "windowDurationMins": 60}, "rateLimitReachedType": "x"})["status"] == "rejected"
    u = usage_from_breakdown({"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 50, "reasoningOutputTokens": 10})
    assert u == {"input_tokens": 60, "cache_read_input_tokens": 40, "cache_creation_input_tokens": 0, "output_tokens": 50,
                 "reasoning_output_tokens": 10}


# ── app-server client ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_appserver_handshake_and_rpc_errors(tmp_path):
    notes = []

    async def on_note(method, params):
        notes.append(method)

    async def on_req(method, params):
        return {}

    srv = AppServer([make_fake_cli(tmp_path, "codex", FAKE), "app-server"], cwd=str(tmp_path / "w"),
                    on_notification=on_note, on_request=on_req,
                    env={**os.environ, "CODEX_HOME": str(tmp_path / "codex-home")}, client_version="9.9")
    info = await srv.start()
    try:
        assert "agentloom; 9.9" in info["userAgent"]
        acc = await srv.request("account/read", {})
        assert acc["account"]["type"] == "chatgpt"
        with pytest.raises(RpcError) as exc:
            await srv.request("no/such", {})
        assert exc.value.code == -32600
    finally:
        await srv.close()
    assert not srv.alive
    assert "configWarning" in notes


# ── adapter, no hub ──────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_run_streams_events_usage_and_persists_thread(tmp_path):
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        res = await adapter.run(ctx_for(col, "hello codex"))
        assert res.ok and res.text == "reply: hello codex"
        kinds = col.kinds()
        assert kinds.count("session") == 1 and "thinking_start" in kinds and "thinking" in kinds and kinds[-1] == "result"
        assert "".join(e["delta"] for e in col.events if e["kind"] == "text") == "Let me look.reply: hello codex"
        assert res.meta["usage"]["input_tokens"] == 60 + len("hello codex") and res.meta["usage"]["output_tokens"] == 50
        assert res.meta["session_id"] and res.meta["context_window"] == 400000
        windows = [u["rate_limit"]["unifiedWindows"] for u in col.usage if u["rate_limit"]["unifiedWindows"].get("seven_day")]
        assert windows and windows[-1]["five_hour"]["utilization"] == 0.42
        state = json.load(open(tmp_path / "state" / "threads.json"))
        assert state["t1"]["codex_thread"] == res.meta["session_id"]
        caps = adapter.capabilities()
        assert [m["id"] for m in caps["models"]] == ["", "gpt-6.2-sol", "gpt-6-luna"]  # hidden model dropped
        assert caps["efforts"] == ["low", "medium", "high", "ultra"]
        starts = [r for r in requests_log(tmp_path) if r["method"] == "thread/start"]
        assert starts[0]["params"]["approvalPolicy"] == "untrusted"
        assert "AgentLoom" in starts[0]["params"]["developerInstructions"]
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_settings_reach_codex_per_turn(tmp_path):
    adapter = codex_adapter(tmp_path, sandbox="danger-full-access")
    col = Collector()
    wire(adapter, col)
    try:
        other = tmp_path / "proj"
        res = await adapter.run(ctx_for(col, "WHOAMI", settings={"model": "gpt-6-luna", "effort": "high", "cwd": str(other)}))
        assert res.text == (f"model=gpt-6-luna|effort=high|cwd={other}|approval=untrusted|sandbox=dangerFullAccess"
                            "|instructions=True|history=False")
        assert adapter.workspace_roots("t1", {"cwd": str(other)})[0] == str(other)
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_resume_after_restart_and_new_thread_when_instructions_change(tmp_path):
    col = Collector()
    first = codex_adapter(tmp_path)
    wire(first, col)
    recent = [{"sender": "me", "role": "human", "content": "earlier"}, {"sender": "cx", "role": "agent", "content": "done"}]
    try:
        r1 = await first.run(ctx_for(col, "WHOAMI", recent=recent))
        assert r1.text.endswith("|history=True")
    finally:
        await first.close()

    second = codex_adapter(tmp_path)
    wire(second, col)
    try:
        r2 = await second.run(ctx_for(col, "WHOAMI", recent=recent + [{"sender": "me", "role": "human", "content": "x"}]))
        assert r2.ok and r2.meta["session_id"] == r1.meta["session_id"]
        assert r2.text.endswith("|history=False"), "a resumed thread only gets what is new"
        assert any(r["method"] == "thread/resume" and r["params"]["threadId"] == r1.meta["session_id"] for r in requests_log(tmp_path))

        r3 = await second.run(ctx_for(col, "WHOAMI", settings={"system_prompt": "be terse"}, recent=recent))
        assert r3.meta["session_id"] != r1.meta["session_id"] and r3.text.endswith("|history=True")
        assert any(e["kind"] == "notice" and "会话指令已更新" in e["text"] for e in col.events)
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_unknown_thread_on_resume_starts_fresh(tmp_path):
    os.makedirs(tmp_path / "state")
    (tmp_path / "state" / "threads.json").write_text(json.dumps({"t1": {"codex_thread": "gone", "instructions_digest": "x"}}))
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        adapter.state["t1"]["instructions_digest"] = __import__("hashlib").sha256(
            adapter._instructions("").encode()).hexdigest()[:16]
        res = await adapter.run(ctx_for(col, "hi"))
        assert res.ok and res.meta["session_id"] != "gone"
        assert any(e["kind"] == "notice" and "无法恢复" in e["text"] for e in col.events)
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_approvals_policy_modes_and_host_rules(tmp_path):
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        # manual: human card, allow once
        res = await adapter.run(ctx_for(col, "CMD:make build"))
        assert res.text == "command accepted" and len(col.approvals) == 1
        card = col.approvals[0]
        assert card["tool_name"] == "Bash" and card["input"]["command"] == "make build"
        assert card["options"] == ["allow_once", "allow_always", "deny"]
        ends = [e for e in col.events if e["kind"] == "tool_end"]
        assert ends[-1]["name"] == "Bash" and not ends[-1]["is_error"] and "ran: make build" in ends[-1]["output"]

        # deny
        col.answer = {"decision": "deny"}
        assert (await adapter.run(ctx_for(col, "CMD:make clean"))).text == "command declined"

        # allow always -> remembered exactly
        col.answer = {"decision": "allow_always"}
        assert (await adapter.run(ctx_for(col, "CMD:make test"))).text == "command accepted"
        n = len(col.approvals)
        assert (await adapter.run(ctx_for(col, "CMD:make test"))).text == "command accepted" and len(col.approvals) == n
        assert ["Bash", "cmd", "make test"] in json.load(open(tmp_path / "state" / "threads.json"))["t1"]["host_rules"]

        # hard deny never reaches a human
        n = len(col.approvals)
        assert (await adapter.run(ctx_for(col, "CMD:cat ~/.ssh/id_ed25519"))).text == "command declined"
        assert len(col.approvals) == n and any("已拦截" in e.get("text", "") for e in col.events)

        # policy-forced ask: no "always" option
        col.answer = {"decision": "allow_once"}
        await adapter.run(ctx_for(col, "CMD:systemctl restart xray"))
        assert col.approvals[-1]["options"] == ["allow_once", "deny"] and col.approvals[-1]["reason"]

        # plan: everything that needs approval is declined without asking
        n = len(col.approvals)
        res = await adapter.run(ctx_for(col, "PATCH:src/a.py", settings={"permission_mode": "plan"}))
        assert res.text == "patch declined" and len(col.approvals) == n

        # acceptEdits: patches inside the workspace pass, commands still ask
        res = await adapter.run(ctx_for(col, "PATCH:src/a.py", settings={"permission_mode": "acceptEdits"}))
        assert res.text == "patch applied" and len(col.approvals) == n
        patch_start = [e for e in col.events if e["kind"] == "tool_start" and e["name"] == "ApplyPatch"][-1]
        assert patch_start["input"]["changes"][0]["diff"].startswith("@@")
        await adapter.run(ctx_for(col, "CMD:make lint", settings={"permission_mode": "acceptEdits"}))
        assert len(col.approvals) == n + 1

        # yolo: forced asks are auto-approved and audited; hard deny still applies
        n = len(col.approvals)
        res = await adapter.run(ctx_for(col, "CMD:systemctl restart caddy", settings={"permission_mode": "yolo"}))
        assert res.text == "command accepted" and len(col.approvals) == n and res.meta["audit"][0]["tool"] == "Bash"
        res = await adapter.run(ctx_for(col, "CMD:cat ~/.ssh/id_rsa", settings={"permission_mode": "yolo"}))
        assert res.text == "command declined"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_yolo_ask_keeps_forced_confirmations_for_humans(tmp_path):
    adapter = codex_adapter(tmp_path, yolo_policy="ask", permission_mode="yolo")
    col = Collector()
    wire(adapter, col)
    try:
        assert (await adapter.run(ctx_for(col, "CMD:make all"))).text == "command accepted" and not col.approvals
        await adapter.run(ctx_for(col, "CMD:systemctl restart xray"))
        assert len(col.approvals) == 1
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_plan_mcp_and_safe_commands_render_as_tools(tmp_path):
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        await adapter.run(ctx_for(col, "PLAN"))
        todo = next(e for e in col.events if e["kind"] == "tool_start" and e["name"] == "TodoWrite")
        assert todo["input"]["todos"] == [{"content": "read code", "status": "completed"}, {"content": "fix bug", "status": "in_progress"}]
        res = await adapter.run(ctx_for(col, "MCP"))
        mcp_end = next(e for e in col.events if e["kind"] == "tool_end" and e["name"] == "mcp__docs__search")
        assert mcp_end["output"] == "found it" and res.meta["tools_used"] == 1
        res = await adapter.run(ctx_for(col, "SAFE:ls -la"))
        assert res.text == "safe done" and not col.approvals
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_interrupt_and_failures(tmp_path):
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        task = asyncio.create_task(adapter.run(ctx_for(col, "SLOW")))
        await wait_for(lambda: _has_text(col))
        assert await adapter.cancel("t1")
        res = await task
        assert res.interrupted and res.ok and res.text.startswith("0 ")

        res = await adapter.run(ctx_for(col, "FAIL"))
        assert not res.ok and "codex login" in res.error
        assert any(e["kind"] == "notice" and e["subtype"] == "api_retry" for e in col.events)

        res = await adapter.run(ctx_for(col, "CRASH"))
        assert not res.ok and "意外退出" in res.error
        res = await adapter.run(ctx_for(col, "after crash"))
        assert res.ok and res.text == "reply: after crash", "the app-server is restarted and the thread resumed"
    finally:
        await adapter.close()


async def _has_text(col):
    return any(e["kind"] == "text" for e in col.events)


@pytest.mark.asyncio
async def test_idle_timeout_interrupts(tmp_path):
    adapter = codex_adapter(tmp_path, max_duration=1)
    col = Collector()
    wire(adapter, col)
    try:
        res = await adapter.run(ctx_for(col, "SLOW"))
        assert res.interrupted and any(e["kind"] == "notice" and e["subtype"] == "timeout" for e in col.events)
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_not_logged_in_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_NOAUTH", "1")
    adapter = codex_adapter(tmp_path)
    col = Collector()
    wire(adapter, col)
    try:
        res = await adapter.run(ctx_for(col, "hello"))
        assert not res.ok and "codex login --device-auth" in res.error
        assert not any(r["method"] == "turn/start" for r in requests_log(tmp_path))
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_missing_binary_is_a_clean_error(tmp_path):
    adapter = CodexAdapter(codex_bin=str(tmp_path / "no-codex"), workdir=str(tmp_path / "w"), state_dir=str(tmp_path / "s"))
    col = Collector()
    try:
        res = await adapter.run(ctx_for(col, "hello"))
        assert not res.ok and "cannot start codex app-server" in res.error
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_aux_uses_codex_exec_with_light_model(tmp_path):
    adapter = codex_adapter(tmp_path)
    try:
        assert await adapter.aux("title", "[用户 me] 续签 caddy 证书") == '"续签证书流程"。'
        call = [r for r in requests_log(tmp_path) if r["method"] == "exec"][-1]["params"]["args"]
        assert call[call.index("-m") + 1] == "gpt-6-luna" and "--ephemeral" in call and 'model_reasoning_effort="low"' in call
        with pytest.raises(ValueError):
            await adapter.aux("poem", "x")
    finally:
        await adapter.close()


# ── through the hub ──────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_codex_worker_end_to_end(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = codex_adapter(tmp_path)
        await hub.worker("cx", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            caps = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cx"]["meta"]["adapter_caps"]
            assert {"approvals", "interrupt", "aux"} <= set(caps["features"])

            r = await c.post(f"{hub.base}/api/send", headers=H,
                             json={"sender": "me", "role": "human", "content": "@cx hello there", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            reply = r.json()["replies"][0]
            assert reply["content"] == "reply: @cx hello there" and reply["meta"]["usage"]["output_tokens"] == 50

            async def titled():
                t = (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()
                return t if t.get("topic_source") == "llm" else None

            assert (await wait_for(titled))["topic"].startswith("标题")

            async def quota():
                ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cx"]
                return (ag.get("usage") or {}).get("windows", {}).get("five_hour")

            assert (await wait_for(quota))["utilization"] in (0.1, 0.42)

            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cx CMD:make deploy", "thread_id": tid})

            async def pending():
                return (await c.get(f"{hub.base}/api/approvals?status=pending&thread_id={tid}", headers=H)).json()["approvals"]

            apr = (await wait_for(pending))[0]
            assert apr["payload"]["tool_name"] == "Bash" and apr["payload"]["input"]["command"] == "make deploy"
            await c.post(f"{hub.base}/api/approvals/{apr['id']}/decide", headers=H, json={"decision": "allow_once"})

            async def second_reply():
                m = await agent_msgs(c, hub.base, tid, "cx")
                return m[-1] if len(m) >= 2 else None

            assert (await wait_for(second_reply))["content"] == "command accepted"

            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cx SLOW", "thread_id": tid})

            async def working():
                ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cx"]
                return (ag.get("working") or {}).get("preview")

            await wait_for(working)
            await asyncio.sleep(0.5)
            await c.post(f"{hub.base}/api/threads/{tid}/interrupt", headers=H, json={})

            async def third_reply():
                m = await agent_msgs(c, hub.base, tid, "cx")
                return m[-1] if len(m) >= 3 else None

            m3 = await wait_for(third_reply, timeout=20)
            assert m3["content"].startswith("0 ")


# ── optional: the real binary (AGENTLOOM_REAL_CODEX=/path/to/codex, CODEX_HOME for its login) ──
@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("AGENTLOOM_REAL_CODEX"), reason="set AGENTLOOM_REAL_CODEX to run against a real codex")
async def test_real_codex_contract(tmp_path):
    adapter = CodexAdapter(
        codex_bin=os.environ["AGENTLOOM_REAL_CODEX"], workdir=str(tmp_path / "work"), state_dir=str(tmp_path / "state"),
        codex_home=os.environ.get("CODEX_HOME", ""), sandbox=os.environ.get("AGENTLOOM_REAL_CODEX_SANDBOX", "danger-full-access"),
    )
    col = Collector()
    wire(adapter, col)
    try:
        res = await adapter.run(ctx_for(col, "Reply with exactly: pong"))
        if adapter._login_error():
            assert not res.ok and res.error == adapter._login_error()
        else:
            assert res.ok and "pong" in res.text.lower() and res.meta["usage"]["output_tokens"] > 0
        await adapter._refresh_models()
        assert len(adapter.capabilities()["models"]) > 1
    finally:
        await adapter.close()
