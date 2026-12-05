"""Tests for hook-driven external agents (public signal + authenticated claim/complete)."""

from __future__ import annotations

import json

import httpx
import pytest

from test_v4_features import ADMIN, Hub

H = {"X-Token": ADMIN}


@pytest.mark.asyncio
async def test_hook_agent_signal_claim_and_complete(tmp_path):
    secret = "s3cr3t-signal-token-for-muse-123456"
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "hook_agents.json").write_text(
        json.dumps(
            {
                "muse": {
                    "signal_secret": secret,
                    "region": "Muse · 云端多模态",
                    "color": "#f59e0b",
                    "mono": "MU",
                    "capabilities": ["video", "multimodal"],
                }
            }
        ),
        encoding="utf-8",
    )
    async with Hub(tmp_path) as hub:
        async with httpx.AsyncClient(timeout=20) as c:
            # 1. Agent appears online
            resp_agents = (await c.get(f"{hub.base}/api/agents", headers=H)).json()
            agents = resp_agents.get("agents", resp_agents)
            assert agents["muse"]["online"] is True
            assert agents["muse"]["meta"]["backend"] == "hook-queue"

            # 2. Public signal rejects wrong secret and shows empty initially
            assert (await c.get(f"{hub.base}/api/hooks/muse/wrong-secret-0000/pending")).status_code == 404
            sig0 = (await c.get(f"{hub.base}/api/hooks/muse/{secret}/pending")).json()
            assert sig0 == {"has_pending": False, "count": 0, "pending_ids": []}

            # 3. Mentioning @muse enqueues a task and flips public signal without leaking content
            sent = (
                await c.post(
                    f"{hub.base}/api/send",
                    headers=H,
                    json={"sender": "me", "role": "human", "content": "@muse 生成一段 5 秒猫咪视频", "wait_for_reply": False},
                )
            ).json()
            tid = sent["thread_id"]
            assert "muse" in sent["delivered"]

            sig1 = (await c.get(f"{hub.base}/api/hooks/muse/{secret}/pending")).json()
            assert sig1["has_pending"] is True and sig1["count"] == 1
            task_id = sig1["pending_ids"][0]
            assert "猫咪" not in json.dumps(sig1, ensure_ascii=False)

            # 4. Claim requires auth; once claimed, public signal clears immediately
            assert (await c.post(f"{hub.base}/api/hooks/muse/claim")).status_code == 401
            claimed = (await c.post(f"{hub.base}/api/hooks/muse/claim", headers=H, json={})).json()
            assert claimed["task"]["task_id"] == task_id
            assert claimed["task"]["thread_id"] == tid
            assert "猫咪视频" in claimed["task"]["content"]

            sig2 = (await c.get(f"{hub.base}/api/hooks/muse/{secret}/pending")).json()
            assert sig2 == {"has_pending": False, "count": 0, "pending_ids": []}

            # 5. Complete posts reply back to the original thread as @muse
            comp = (
                await c.post(
                    f"{hub.base}/api/hooks/muse/complete",
                    headers=H,
                    json={"task_id": task_id, "reply": "视频已生成完毕！", "status": "done"},
                )
            ).json()
            assert comp["ok"] is True and comp["status"] == "done"

            td = (await c.get(f"{hub.base}/api/threads/{tid}", headers=H)).json()
            muse_msgs = [m for m in td["messages"] if m["sender"] == "muse"]
            assert len(muse_msgs) == 1 and "视频已生成完毕" in muse_msgs[0]["content"]
