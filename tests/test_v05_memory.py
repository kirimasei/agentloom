"""Batch C: layered memory (core + relevance within a budget), merge/supersede/pin, dedupe, session-aware injection."""

import httpx
import pytest

from agentloom.hub.memory import find_stale_memories, plan_dedupe, rank, select_for_injection, similarity, terms
from agentloom.protocol import extract_memory_directives, extract_memory_forget_directives, format_memories
from test_v4_features import ADMIN, Hub, Scripted, agent_msgs, claude_adapter

H = {"X-Token": ADMIN}


def _m(i, title, content, scope="global", pinned=False, updated="2026-12-01T00:00:00+00:00"):
    return {"id": f"mem_{i}", "scope": scope, "title": title, "content": content, "pinned": pinned, "updated_at": updated}


# ── pure logic ───────────────────────────────────────────────────────────
def test_terms_and_similarity_cover_chinese_and_english():
    t = terms("续签 Caddy 证书 and deploy")
    assert {"caddy", "deploy", "续签", "证书"} <= t
    assert similarity("主力机内存上限 MemoryMax=10.5G", "主力机内存上限 MemoryMax=8G") > 0.5
    assert similarity("主力机内存上限", "用户喜欢中文回答") < 0.2


def test_rank_and_budgeted_selection():
    mems = [
        _m(1, "caddy 证书", "Caddy 证书由 acme 自动续签，配置在 /etc/caddy/Caddyfile"),
        _m(2, "无关大段", "x" * 5000),
        _m(3, "用户偏好", "回答用中文", pinned=True),
        _m(4, "线程摘要", "上次讨论了证书", scope="thread:t1"),
    ]
    ranked = [m["id"] for _s, m in rank("帮我续签 caddy 证书", [m for m in mems if not m["pinned"]], thread_id="t1")]
    assert ranked[0] in ("mem_1", "mem_4") and ranked[-1] == "mem_2"
    picked = select_for_injection(mems, "帮我续签 caddy 证书", thread_id="t1", budget=1200)
    ids = [m["id"] for m in picked]
    assert ids[0] == "mem_3" and picked[0]["tier"] == "core"
    assert "mem_1" in ids and "mem_4" in ids and "mem_2" not in ids  # irrelevant big one dropped under pressure
    # small sets: everything fits -> all injected
    small = select_for_injection(mems[:1] + mems[2:], "hello", budget=6000)
    assert {m["id"] for m in small} == {"mem_1", "mem_3", "mem_4"}


def test_plan_dedupe_keeps_latest_or_pinned():
    mems = [
        _m(1, "主力机环境要点", "MemoryHigh=6G MemoryMax=8G", scope="agent:oci-b", updated="2026-12-01T01:00:00+00:00"),
        _m(2, "主力机环境要点", "MemoryHigh=9G MemoryMax=10.5G", scope="agent:oci-b", updated="2026-12-01T05:00:00+00:00"),
        _m(3, "别的", "完全不同的内容", scope="agent:oci-b"),
        _m(4, "主力机环境要点", "global 里同名但不同 scope", scope="global"),
    ]
    plan = plan_dedupe(mems)
    assert len(plan) == 1 and plan[0]["keep"]["id"] == "mem_2" and [d["id"] for d in plan[0]["supersede"]] == ["mem_1"]


def test_directive_options_and_tiered_format():
    items = extract_memory_directives("[[MEMORY: agent:x | 标题 | supersedes=mem_9 | pin]]\n内容\n[[/MEMORY]]")
    assert items == [{"scope": "agent:x", "title": "标题", "content": "内容", "supersedes": "mem_9", "pin": True}]
    block = format_memories([{**_m(1, "a", "A"), "tier": "core"}, {**_m(2, "b", "B"), "tier": "relevant"}])
    assert block.index("核心（始终有效）") < block.index("与本条消息相关")
    assert "[mem_1]" in block and "[mem_2]" in block
    forgets = extract_memory_forget_directives("ok\n[[MEMORY_FORGET: mem_42 | outdated]]")
    assert forgets == [{"memory_id": "mem_42", "reason": "outdated"}]


def test_stale_memory_skipped_on_zero_overlap_and_prunable():
    old = _m(1, "旧排障", "临时修复了某个网络抖动", updated="2025-01-01T00:00:00+00:00")
    old["use_count"] = 0
    fresh = _m(2, "当前规范", "代码放在 D:/Projects", updated="2026-12-05T00:00:00+00:00")
    picked = select_for_injection([old, fresh], "查看项目目录", budget=6000, stale_days=30)
    assert [m["id"] for m in picked] == ["mem_2"]
    # When query explicitly matches the old memory, it is still recalled
    recalled = select_for_injection([old, fresh], "网络抖动", budget=6000, stale_days=30)
    assert {m["id"] for m in recalled} == {"mem_1", "mem_2"}
    assert [m["id"] for m in find_stale_memories([old, fresh], max_age_days=45)] == ["mem_1"]


# ── hub integration ──────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_injection_merge_supersede_pin_and_dedupe(tmp_path):
    async with Hub(tmp_path, inject_memory_chars=1500) as hub:
        bot = Scripted()
        await hub.worker("bot", bot)
        async with httpx.AsyncClient(timeout=30) as c:
            async def add(**body):
                r = await c.post(f"{hub.base}/api/memories", headers=H, json=body)
                assert r.status_code == 200, r.text
                return r.json()["memory"]

            await add(scope="global", title="用户偏好", content="回答请用中文", pinned=True)
            cert = await add(scope="global", title="caddy 证书", content="Caddy 证书由 acme 自动续签，配置在 /etc/caddy/Caddyfile")
            for i in range(6):
                await add(scope="global", title=f"无关 {i}", content=f"第{i}条与当前任务无关的长内容 " + "填充" * 300)

            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 帮我续签 caddy 证书", "wait_for_reply": True, "timeout": 20})
            tid = r.json()["thread_id"]
            injected = bot.seen[-1]["memories"]
            titles = [m["title"] for m in injected]
            assert injected[0]["tier"] == "core" and titles[0] == "用户偏好"
            assert "caddy 证书" in titles and len(titles) < 8, titles
            used = (await c.get(f"{hub.base}/api/memories?q=acme", headers=H)).json()["memories"][0]
            assert used["use_count"] >= 1

            # near-duplicate content with another title merges into the existing memory
            bot.replies = ["ok\n[[MEMORY: global | 证书续签方式]]\nCaddy 证书由 acme 自动续签，配置在 /etc/caddy/Caddyfile（已确认）\n[[/MEMORY]]"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 记一下", "thread_id": tid, "wait_for_reply": True, "timeout": 20})
            assert "已合并到相似记忆" in r.json()["replies"][0]["content"] and cert["id"] in r.json()["replies"][0]["content"]
            merged = (await c.get(f"{hub.base}/api/memories?q=已确认", headers=H)).json()["memories"]
            assert len(merged) == 1 and merged[0]["id"] == cert["id"] and merged[0]["revision"] == 2 and merged[0]["history"]

            # explicit supersede + pin
            bot.replies = [f"ok\n[[MEMORY: global | 证书（新） | supersedes={cert['id']} | pin]]\n改用 DNS-01 续签\n[[/MEMORY]]"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 更新", "thread_id": tid, "wait_for_reply": True, "timeout": 20})
            assert "🧠 已更新（global）：证书（新）" in r.json()["replies"][0]["content"]
            mem = (await c.get(f"{hub.base}/api/memories?q=DNS-01", headers=H)).json()["memories"][0]
            assert mem["id"] == cert["id"] and mem["title"] == "证书（新）" and mem["pinned"] is True

            # dedupe: three copies added explicitly (dedupe=false) -> plan -> apply -> hidden -> restore
            dups = [await add(scope="project:p1", title="部署步骤", content=f"先备份数据库再升级 Hub {i}") for i in range(3)]
            plan = (await c.post(f"{hub.base}/api/memories/dedupe", headers=H, json={"dry_run": True})).json()
            group = [g for g in plan["groups"] if g["scope"] == "project:p1"][0]
            assert len(group["supersede"]) == 2 and plan["superseded"] == 0
            done = (await c.post(f"{hub.base}/api/memories/dedupe", headers=H, json={"dry_run": False, "scopes": ["project:p1"]})).json()
            assert done["superseded"] == 2
            visible = (await c.get(f"{hub.base}/api/memories?scope=project:p1", headers=H)).json()["memories"]
            assert len(visible) == 1
            everything = (await c.get(f"{hub.base}/api/memories?scope=project:p1&include_superseded=true", headers=H)).json()["memories"]
            assert len(everything) == 3
            hidden = [m for m in everything if m["superseded_by"]][0]
            r = await c.patch(f"{hub.base}/api/memories/{hidden['id']}", headers=H, json={"superseded_by": ""})
            assert r.json()["memory"]["superseded_by"] == ""
            op = (await c.post(f"{hub.base}/api/tokens", headers=H, json={"name": "op", "role": "operator"})).json()["token"]
            assert (await c.post(f"{hub.base}/api/memories/dedupe", headers={"X-Token": op}, json={})).status_code == 403
            assert len(dups) == 3

            # agent-initiated [[MEMORY_FORGET: id]] soft-archives an outdated memory
            temp_mem = await add(scope="agent:bot", title="临时状态", content="工具刚恢复")
            bot.replies = [f"done\n[[MEMORY_FORGET: {temp_mem['id']} | one-off]]"]
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@bot 清理过期记忆", "thread_id": tid, "wait_for_reply": True, "timeout": 20})
            assert "已归档过期记忆" in r.json()["replies"][0]["content"]
            still_active = (await c.get(f"{hub.base}/api/memories?scope=agent:bot", headers=H)).json()["memories"]
            assert all(m["id"] != temp_mem["id"] for m in still_active)


@pytest.mark.asyncio
async def test_claude_session_does_not_reinject_unchanged_memories(tmp_path):
    async with Hub(tmp_path) as hub:
        adapter = claude_adapter(tmp_path)
        await hub.worker("cc", adapter)
        async with httpx.AsyncClient(timeout=30) as c:
            await c.post(f"{hub.base}/api/memories", headers=H, json={"scope": "global", "title": "时区", "content": "用户在 UTC+8"})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc 第一条", "wait_for_reply": True, "timeout": 30})
            tid = r.json()["thread_id"]
            assert "用户在 UTC+8" in r.json()["replies"][0]["content"]  # fake CLI echoes the turn
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc 第二条", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert "用户在 UTC+8" not in r.json()["replies"][0]["content"]
            # an update is injected again
            mid = (await c.get(f"{hub.base}/api/memories?q=UTC", headers=H)).json()["memories"][0]["id"]
            await c.patch(f"{hub.base}/api/memories/{mid}", headers=H, json={"content": "用户在 UTC+9"})
            r = await c.post(f"{hub.base}/api/send", headers=H, json={"sender": "me", "role": "human", "content": "@cc 第三条", "thread_id": tid, "wait_for_reply": True, "timeout": 30})
            assert "用户在 UTC+9" in r.json()["replies"][0]["content"]
            msgs = await agent_msgs(c, hub.base, tid, "cc")
            assert len(msgs) == 3
        await adapter.close()
