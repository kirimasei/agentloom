"""Batch D: thread categories + pin, rule/LLM titles (manual wins), usage totals, auto-archive, close -> summary."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agentloom.hub.threadmeta import classify, clean_llm_title, rule_title
from test_v4_features import ADMIN, Hub, Scripted, agent_msgs, claude_adapter, wait_for

H = {"X-Token": ADMIN}


def test_classify_and_titles():
    assert classify("@a 重启一下 caddy 看看状态") == "chore"
    assert classify("@a 帮我设计 v0.5 的记忆系统重构方案，分批实现") == "work"
    assert classify("x" * 400) == "work"
    assert classify("all good", sender_role="agent") == "chore"
    assert rule_title("@cc @dd 你好，请帮我续签 caddy 证书。然后重启") == "续签 caddy 证书"
    assert rule_title("@only") == ""
    assert clean_llm_title('标题：「续签证书流程」。') == "续签证书流程"
    assert clean_llm_title("\n\n" + "很长的标题" * 10) == ("很长的标题" * 10)[:16]
    assert clean_llm_title("Renew the Caddy TLS certificate quickly") == "Renew the Caddy TLS certificate "[:32].strip()


@pytest.mark.asyncio
async def test_llm_title_usage_category_pin_manual_rename_and_summary(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            caps = (await c.get(f"{hub.base}/api/agents", headers=H)).json()["cc"]["meta"]["adapter_caps"]
            assert "aux" in caps["features"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc 你好，请帮我续签 caddy 证书。然后告诉我结果", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]

            async def thread():
                d = (await c.get(f"{hub.base}/api/threads", headers=H)).json()
                return d.get(tid)

            t0 = await thread()
            assert t0["category"] in ("work", "chore")

            async def llm_titled():
                t = await thread()
                return t if t and t.get("topic_source") == "llm" else None

            t1 = await wait_for(llm_titled, timeout=20)
            assert t1["topic"] == "续签证书流程"
            assert t1["usage"]["output_tokens"] == 5 and t1["usage"]["turns"] == 1 and t1["usage"]["by_agent"]["cc"]["turns"] == 1
            assert abs(t1["usage"]["cost_usd"] - 0.001) < 1e-9

            # category / pin
            assert (await c.patch(f"{hub.base}/api/threads/{tid}", headers=H, json={"category": "nope"})).status_code == 400
            r = await c.patch(f"{hub.base}/api/threads/{tid}", headers=H, json={"category": "work", "pinned": True})
            assert r.status_code == 200 and r.json()["thread"]["category"] == "work" and r.json()["thread"]["pinned"] is True
            # manual rename always wins
            await c.patch(f"{hub.base}/api/threads/{tid}", headers=H, json={"topic": "我的证书任务"})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc 再检查一次", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            await asyncio.sleep(0.5)
            t2 = await thread()
            assert t2["topic"] == "我的证书任务" and t2["topic_source"] == "manual"
            assert t2["usage"]["turns"] == 2

            # closing a thread writes an episodic summary memory (thread scope when no project)
            await c.post(f"{hub.base}/api/thread/{tid}/close", headers=H)

            async def summary():
                mems = (await c.get(f"{hub.base}/api/memories?scope=thread:{tid}", headers=H)).json()["memories"]
                return mems[0] if mems else None

            mem = await wait_for(summary, timeout=20)
            assert mem["title"].startswith("对话摘要：我的证书任务") and mem["content"].startswith("摘要：")
        await adapter.close()


@pytest.mark.asyncio
async def test_auto_archive_and_persistence(tmp_path):
    async with Hub(tmp_path) as hub:
        await hub.worker("bot", Scripted())
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 重启看看状态", "wait_for_reply": True, "timeout": 20})
            chore = r.json()["thread_id"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 重启服务检查日志", "wait_for_reply": True, "timeout": 20})
            pinned_chore = r.json()["thread_id"]
            await c.patch(f"{hub.base}/api/threads/{pinned_chore}", headers=H, json={"pinned": True})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 设计一下新的架构方案", "wait_for_reply": True, "timeout": 20})
            work = r.json()["thread_id"]
            state = hub.server.config.app.state.hub
            assert state.threads[chore].category == "chore" and state.threads[work].category == "work"
            moved = await state.archive_idle_chores(now=datetime.now(timezone.utc) + timedelta(days=8))
            assert moved == 1
            d = (await c.get(f"{hub.base}/api/threads", headers=H)).json()
            assert d[chore]["category"] == "archived" and d[pinned_chore]["category"] == "chore" and d[work]["category"] == "work"
            assert d[chore]["topic"] == "重启看看状态" and d[chore]["topic_source"] == "auto"

    async with Hub(tmp_path) as hub2:
        async with httpx.AsyncClient(timeout=30) as c:
            d = (await c.get(f"{hub2.base}/api/threads", headers=H)).json()
            assert d[chore]["category"] == "archived" and d[pinned_chore]["pinned"] is True
