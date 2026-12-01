"""v0.5 collaboration features: persistent label overrides, token kinds and agent cross-review grants."""

import asyncio
import json

import httpx
import pytest

from agentloom.mcp.server import AgentLoomMCPClient
from agentloom.protocol import extract_approval_directives, format_pending_approvals
from agentloom.worker.adapters import BaseAdapter
from test_v4_features import ADMIN, Hub, Scripted, agent_msgs, claude_adapter, wait_for

H = {"X-Token": ADMIN}


class Reviewer(BaseAdapter):
    """Approves (or rejects) the first pending approval it is shown."""

    adapter_name = "reviewer"

    def __init__(self, verdict: str = "APPROVE", note: str = "看过命令，只读操作，合规"):
        self.verdict = verdict
        self.note = note
        self.seen: list[dict] = []

    async def invoke(self, prompt, thread_id, sender, raw_msg, on_chunk=None):
        self.seen.append(raw_msg)
        pend = raw_msg.get("pending_approvals") or []
        if not pend:
            return "nothing to review"
        assert "[待你审查的审批请求]" in prompt
        return f"审查结论如下\n[[{self.verdict}: {pend[0]['id']} | {self.note}]]"


async def _token(c, base, name, role="operator", allowed=None, kind=""):
    r = await c.post(
        f"{base}/api/tokens",
        headers=H,
        json={"name": name, "role": role, "allowed_agents": allowed or ["*"], "kind": kind},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ── protocol helpers ─────────────────────────────────────────────────────
def test_approval_directive_parsing():
    text = (
        "说明一下\n"
        "[[APPROVE: apr_1_aa | 只读命令]]\n"
        "```\n[[REJECT: apr_2_bb | inside code]]\n```\n"
        "  [[REJECT: apr_3_cc | 会删数据]]\n"
        "inline `[[APPROVE: apr_4_dd | x]]` is not a directive\n"
        "[[APPROVE: apr_1_aa | duplicate]]\n"
    )
    assert extract_approval_directives(text) == [
        ("approved", "apr_1_aa", "只读命令"),
        ("rejected", "apr_3_cc", "会删数据"),
    ]
    block = format_pending_approvals([{"id": "apr_9", "requester": "kimi", "target_agent": "dev", "action": "x", "summary": "y"}])
    assert "#apr_9" in block and "[[APPROVE: <id> | 理由]]" in block
    assert format_pending_approvals([]) == ""


# ── persistent display overrides ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_label_overrides_survive_reconnect_and_restart(tmp_path):
    async with Hub(tmp_path) as hub:
        await hub.worker("n1", Scripted(), region="worker-region", color="#111111", mono="w1")
        async with httpx.AsyncClient(timeout=20) as c:
            op = await _token(c, hub.base, "op1")
            r = await c.patch(f"{hub.base}/api/agents/n1/meta", headers={"X-Token": op["token"]}, json={"region": "x"})
            assert r.status_code == 403
            r = await c.patch(
                f"{hub.base}/api/agents/n1/meta", headers=H, json={"region": "甲骨文B · 主力", "mono": "ob", "color": "#22C55E"}
            )
            assert r.status_code == 200 and r.json()["overrides"] == {"region": "甲骨文B · 主力", "mono": "OB", "color": "#22c55e"}
            meta = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["n1"]["meta"]
            assert (meta["region"], meta["mono"], meta["color"]) == ("甲骨文B · 主力", "OB", "#22c55e")

            # the worker re-registers with its own (old) labels: overrides still win
            await hub.workers[0].ws.close()

            async def back_online():
                ag = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["n1"]
                return ag["online"] and ag

            await asyncio.sleep(0.5)
            ag = await wait_for(back_online, timeout=20)
            assert ag["meta"]["region"] == "甲骨文B · 主力"

            # "" drops one override -> worker-reported value shows again
            r = await c.patch(f"{hub.base}/api/agents/n1/meta", headers=H, json={"color": ""})
            assert r.json()["meta"]["color"] == "#111111"

    # hub restart on the same data dir keeps the overrides
    async with Hub(tmp_path) as hub2:
        await hub2.worker("n1", Scripted(), region="worker-region", color="#111111", mono="w1")
        async with httpx.AsyncClient(timeout=20) as c:
            meta = (await c.get(f"{hub2.base}/api/agents", headers=H)).json()["n1"]["meta"]
            assert meta["region"] == "甲骨文B · 主力" and meta["mono"] == "OB" and meta["color"] == "#111111"


# ── token kinds ──────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_token_kind_create_list_patch(tmp_path):
    async with Hub(tmp_path) as hub:
        async with httpx.AsyncClient(timeout=20) as c:
            t = await _token(c, hub.base, "kimi", kind="agent")
            assert t["kind"] == "agent"
            who = (await c.get(f"{hub.base}/api/auth/whoami", headers={"X-Token": t["token"]})).json()
            assert who.get("kind") == "agent" or who.get("principal", {}).get("kind") == "agent"
            bad = await c.post(f"{hub.base}/api/tokens", headers=H, json={"name": "x", "role": "admin", "kind": "agent"})
            assert bad.status_code == 400
            bad = await c.post(f"{hub.base}/api/tokens", headers=H, json={"name": "x", "kind": "robot"})
            assert bad.status_code == 400
            human = await _token(c, hub.base, "friend")
            r = await c.patch(f"{hub.base}/api/tokens/{human['id']}", headers=H, json={"kind": "agent"})
            assert r.status_code == 200
            listed = {x["id"]: x for x in (await c.get(f"{hub.base}/api/tokens", headers=H)).json()["tokens"]}
            assert listed[human["id"]]["kind"] == "agent" and listed[t["id"]]["kind"] == "agent"


# ── agent cross-review ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_agent_cross_review_rules(tmp_path):
    async with Hub(tmp_path) as hub:
        await hub.worker("dev", Scripted())
        async with httpx.AsyncClient(timeout=30) as c:
            kimi = await _token(c, hub.base, "kimi", kind="agent")
            friend = await _token(c, hub.base, "friend", allowed=["dev"])
            KH = {"X-Token": kimi["token"]}
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@dev hi", "wait_for_reply": True, "timeout": 20})
            tid = r.json()["thread_id"]

            async def new_approval(headers, **payload):
                body = {"action": "deploy-test", "summary": "部署到测试环境", "thread_id": tid, "target_agent": "dev"}
                body.update(payload)
                rr = await c.post(f"{hub.base}/api/approvals", headers=headers, json=body)
                assert rr.status_code == 200, rr.text
                return rr.json()["approval"]["id"]

            async def decide(headers, aid, decision="approved", note="核对过参数，合规"):
                return await c.post(f"{hub.base}/api/approvals/{aid}/decide", headers=headers, json={"decision": decision, "note": note})

            a1 = await new_approval(H)  # requested by the (human) admin
            # no grant yet -> agents may not decide; MCP header makes even an admin token count as an agent
            r = await decide(KH, a1)
            assert r.status_code == 403 and "未开启智能体互审" in r.json()["detail"]
            r = await decide({**H, "X-AgentLoom-Client": "mcp"}, a1)
            assert r.status_code == 403

            # only admins can open a grant
            g = {"approvers": ["kimi", "rev"], "minutes": 30, "max_decisions": 3}
            r = await c.put(f"{hub.base}/api/threads/{tid}/agent-approvals", headers={"X-Token": friend["token"]}, json=g)
            assert r.status_code == 403
            r = await c.put(f"{hub.base}/api/threads/{tid}/agent-approvals", headers=H, json=g)
            assert r.status_code == 200 and r.json()["grant"]["active"] is True
            th = (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()
            info = th.get("thread") or th
            assert (info.get("agent_approvals") or {}).get("approvers") == ["kimi", "rev"]

            # reason is mandatory; allow_always is downgraded for agents
            r = await decide(KH, a1, note="ok")
            assert r.status_code == 400
            r = await decide(KH, a1, decision="allow_always")
            assert r.status_code == 200
            ap = r.json()["approval"]
            assert ap["status"] == "approved" and ap["decided_by"] == "kimi" and ap["decider_kind"] == "agent"
            assert ap["decision_note"].startswith("[智能体审批]") and "总是允许" not in ap["decision_note"]

            # no self-review
            a2 = await new_approval(KH)
            r = await decide(KH, a2)
            assert r.status_code == 403 and "自己" in r.json()["detail"]

            # high-risk requests stay with humans
            a3 = await new_approval(H, payload={"risk": "high"})
            r = await decide(KH, a3)
            assert r.status_code == 403 and "高危" in r.json()["detail"]
            assert (await decide(H, a3, decision="rejected", note="人类拒绝")).status_code == 200

            # human operators keep their ACL-based rights (no grant needed)
            a4 = await new_approval(H)
            r = await decide({"X-Token": friend["token"]}, a4, note="")
            assert r.status_code == 200 and r.json()["approval"]["decider_kind"] == "human"

            # decision budget: max_decisions=3 (one used above)
            a5, a6, a7 = await new_approval(H), await new_approval(H), await new_approval(H)
            assert (await decide(KH, a5)).status_code == 200
            assert (await decide(KH, a6, decision="rejected", note="参数不对，拒绝")).status_code == 200
            r = await decide(KH, a7)
            assert r.status_code == 403  # budget exhausted
            grant = (await c.get(f"{hub.base}/api/threads/{tid}/agent-approvals", headers=H)).json()["grant"]
            assert grant["used"] == 3 and grant["active"] is False

            # revoke
            r = await c.delete(f"{hub.base}/api/threads/{tid}/agent-approvals", headers=H)
            assert r.json()["removed"] is True
            msgs = [m["content"] for m in (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()["messages"]]
            assert any("智能体互审已开启" in m for m in msgs) and any("智能体互审已关闭" in m for m in msgs)
            assert any("🤖 kimi（智能体）" in m for m in msgs)

            # MCP tools (sync client -> run in a thread)
            mcp = AgentLoomMCPClient(hub.base, kimi["token"], "kimi")
            listed = await asyncio.to_thread(mcp.handle_tool_call, "agentloom_list_approvals", {"thread_id": tid})
            assert any(a["id"] == a7 for a in listed["approvals"]) and listed["grant"] is None
            res = await asyncio.to_thread(
                mcp.handle_tool_call, "agentloom_decide_approval", {"approval_id": a7, "decision": "approved", "note": "看过了"}
            )
            assert "error" in res  # grant revoked


@pytest.mark.asyncio
async def test_worker_agent_reviews_claude_tool_call(tmp_path):
    """dev (Claude session) asks to run a tool; rev (another worker) is pinged and approves via directive."""
    async with Hub(tmp_path) as hub:
        dev = claude_adapter(tmp_path)
        rev = Reviewer()
        await hub.worker("dev", dev)
        await hub.worker("rev", rev)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@dev hello", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            g = await c.put(f"{hub.base}/api/threads/{tid}/agent-approvals", headers=H, json={"approvers": ["rev"], "minutes": 10, "max_decisions": 5})
            assert g.status_code == 200

            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@dev TOOL:ls -la", "thread_id": tid})

            async def tool_done():
                m = await agent_msgs(c, hub.base, tid, "dev")
                return m[-1] if len(m) >= 2 else None

            m = await wait_for(tool_done, timeout=30)
            assert m["content"] == "tool ok"
            apr = (await c.get(f"{hub.base}/api/approvals?thread_id={tid}", headers=H)).json()["approvals"][0]
            assert apr["status"] == "approved" and apr["decided_by"] == "rev" and apr["decider_kind"] == "agent"
            assert rev.seen and rev.seen[0]["pending_approvals"][0]["id"] == apr["id"]
            rev_msgs = await agent_msgs(c, hub.base, tid, "rev")
            assert rev_msgs and "审批决定已提交" in rev_msgs[-1]["content"]
            sys_msgs = [x["content"] for x in (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()["messages"] if x["sender"] == "system"]
            assert any("[待互审" in s and "@rev" in s for s in sys_msgs)

            # a policy-forced ask (high risk) is NOT routed to agents and stays pending for humans
            await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@dev TOOL:systemctl restart caddy", "thread_id": tid})

            async def forced_pending():
                a = (await c.get(f"{hub.base}/api/approvals?status=pending&thread_id={tid}", headers=H)).json()["approvals"]
                return a

            forced = (await wait_for(forced_pending))[0]
            assert forced["payload"]["reason"]
            await asyncio.sleep(1.0)
            assert len(rev.seen) == 1, "high-risk approvals must not ping agent reviewers"
            # a worker trying anyway via directive is refused and the refusal is visible in the thread
            ok = await hub.workers[1].send_json({"type": "approval_decide", "approval_id": forced["id"], "decision": "approved", "note": "我觉得可以"})
            assert ok

            async def refused():
                ms = [x["content"] for x in (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()["messages"]]
                return any("智能体审批未生效" in x for x in ms)

            await wait_for(refused)
            await c.post(f"{hub.base}/api/approvals/{forced['id']}/decide", headers=H, json={"decision": "deny", "note": "不重启"})
        await dev.close()


# ── memory writes are acknowledged; same scope + title updates in place ──
@pytest.mark.asyncio
async def test_memory_ack_and_update_in_place(tmp_path):
    async with Hub(tmp_path) as hub:
        bot = Scripted()
        bot.replies = [
            "ok\n[[MEMORY: agent:bot | 环境要点]]\nMemoryMax=8G\n[[/MEMORY]]",
            "ok\n[[MEMORY: agent:bot | 环境要点]]\nMemoryMax=10.5G（已实测）\n[[/MEMORY]]\n[[MEMORY: global | 空]]\n\n[[/MEMORY]]",
        ]
        w = await hub.worker("bot", bot)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot one", "wait_for_reply": True, "timeout": 20})
            tid = r.json()["thread_id"]
            assert "🧠 已记住（agent:bot）：环境要点" in r.json()["replies"][0]["content"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot two", "thread_id": tid, "wait_for_reply": True, "timeout": 20})
            second = r.json()["replies"][0]["content"]
            assert "🧠 已更新（agent:bot）：环境要点" in second and "[[MEMORY" not in second
            mems = (await c.get(f"{hub.base}/api/memories?scope=agent:bot", headers=H)).json()["memories"]
            assert len(mems) == 1 and "10.5G" in mems[0]["content"]

            # no hub ack (socket gone) -> the receipt must not claim success
            await w.ws.close()
            await asyncio.sleep(0.3)
            out = await w._process_memory_directives("x\n[[MEMORY: global | t]]\nfact\n[[/MEMORY]]", tid)
            assert "⚠️ 记忆未保存（global）：t" in out
