"""Tests for AgentLoom Hub v4 API enhancements (mentions, thread metadata, meta.color, pagination)."""

from pathlib import Path

from fastapi.testclient import TestClient

from agentloom.hub.app import create_app
from agentloom.hub.config import HubConfig


def _make_client(tmp_path: Path) -> TestClient:
    cfg = HubConfig(
        data_dir=str(tmp_path),
        admin_token="root-secret-v4",
    )
    return TestClient(create_app(cfg))


def test_hub_v4_mentions_meta_color_and_pagination(tmp_path: Path):
    with _make_client(tmp_path) as client:
        headers = {"X-Token": "root-secret-v4"}

        # Issue a scoped operator token to test admin vs non-admin on meta.color
        op_res = client.post(
            "/api/tokens",
            headers=headers,
            json={"name": "alice", "role": "operator", "allowed_agents": ["*"]},
        )
        assert op_res.status_code == 200
        op_token = op_res.json()["token"]

        # (3) Agent registration with meta.color (#RRGGBB normalized to #rrggbb)
        with client.websocket_connect("/ws") as agent_ws, client.websocket_connect("/ws") as ui_ws:
            agent_ws.send_json(
                {
                    "type": "register",
                    "agent_name": "alpha-node",
                    "role": "agent",
                    "token": "root-secret-v4",
                    "meta": {"region": "us-east", "color": "#38BDF8"},
                }
            )
            reg_ack = agent_ws.receive_json()
            assert reg_ack["type"] == "registered"

            ui_ws.send_json(
                {
                    "type": "register",
                    "agent_name": "web-ui-test",
                    "role": "human",
                    "token": "root-secret-v4",
                }
            )
            ui_reg = ui_ws.receive_json()
            assert ui_reg["type"] == "registered"
            assert ui_reg["agents"]["alpha-node"]["meta"]["color"] == "#38bdf8"

            # Non-admin cannot set meta.color
            r_forbid = client.patch(
                "/api/agents/alpha-node/meta",
                headers={"X-Token": op_token},
                json={"color": "#ff00aa"},
            )
            assert r_forbid.status_code == 403

            # Invalid hex rejected
            r_bad = client.patch(
                "/api/agents/alpha-node/meta",
                headers=headers,
                json={"color": "red"},
            )
            assert r_bad.status_code == 400

            # Admin updates meta.color
            r_ok = client.patch(
                "/api/agents/alpha-node/meta",
                headers=headers,
                json={"color": "#FF5500"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["meta"]["color"] == "#ff5500"

            # Drain agents_update event on UI WS
            ev_agents = ui_ws.receive_json()
            assert ev_agents["type"] == "agents_update"
            assert ev_agents["agents"]["alpha-node"]["meta"]["color"] == "#ff5500"

            # (1) & (2) Send messages containing known and unknown @mentions
            tid = None
            for idx in range(5):
                res = client.post(
                    "/api/send",
                    headers=headers,
                    json={
                        "sender": "alice",
                        "thread_id": tid,
                        "content": f"msg {idx} ping @alpha-node and @unknown-ghost",
                        "wait_for_reply": False,
                    },
                )
                assert res.status_code == 200
                tid = res.json()["thread_id"]

                # Collect broadcast + thread_update from ui_ws
                saw_broadcast = False
                saw_thread_update = False
                for _ in range(4):
                    ev = ui_ws.receive_json()
                    if ev["type"] == "broadcast":
                        saw_broadcast = True
                        assert ev["mentions"] == ["alpha-node"]
                        assert "id" in ev
                    elif ev["type"] == "thread_update":
                        saw_thread_update = True
                        t_ev = ev["thread"]
                        assert t_ev["last_message"]["sender"] == "alice"
                        assert "preview" in t_ev["last_message"]
                        assert "participants" in t_ev
                        assert "round_count" in t_ev
                        assert "max_rounds" in t_ev
                        assert "is_closed" in t_ev
                    if saw_broadcast and saw_thread_update:
                        break
                assert saw_broadcast and saw_thread_update

        # (2) Verify GET /api/threads fields
        threads_resp = client.get("/api/threads", headers=headers)
        assert threads_resp.status_code == 200
        t_item = threads_resp.json()[tid]
        assert t_item["last_message"]["sender"] == "alice"
        assert "msg 4" in t_item["last_message"]["preview"]
        assert "alice" in t_item["participants"]
        assert t_item["round_count"] == 5
        assert t_item["max_rounds"] == 0  # unlimited by default
        assert t_item["is_closed"] is False

        # (4) Verify paginated GET /api/threads/{id}?limit=2&before=<message_id>
        page1 = client.get(f"/api/threads/{tid}?limit=2", headers=headers).json()
        assert len(page1["messages"]) == 2
        assert page1["has_more"] is True
        assert [m["content"].split()[1] for m in page1["messages"]] == ["3", "4"]
        assert all(m["mentions"] == ["alpha-node"] for m in page1["messages"])

        first_id_on_page1 = page1["messages"][0]["id"]
        page2 = client.get(
            f"/api/threads/{tid}?limit=2&before={first_id_on_page1}",
            headers=headers,
        ).json()
        assert len(page2["messages"]) == 2
        assert page2["has_more"] is True
        assert [m["content"].split()[1] for m in page2["messages"]] == ["1", "2"]

        first_id_on_page2 = page2["messages"][0]["id"]
        page3 = client.get(
            f"/api/threads/{tid}?limit=2&before={first_id_on_page2}",
            headers=headers,
        ).json()
        assert len(page3["messages"]) == 1
        assert page3["has_more"] is False
        assert page3["messages"][0]["content"].startswith("msg 0 ")


def test_security_headers_and_login_rate_limit(tmp_path: Path):
    with _make_client(tmp_path) as client:
        # Security headers on served index.html
        r_root = client.get("/")
        assert r_root.status_code == 200
        csp = r_root.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "connect-src 'self' ws: wss:" in csp
        assert r_root.headers.get("x-content-type-options") == "nosniff"
        assert r_root.headers.get("referrer-policy") == "no-referrer"
        assert r_root.headers.get("x-frame-options") == "DENY"

        # Login rate limiting after repeated failed attempts from same IP
        bad_headers = {"X-Token": "wrong-token", "X-Forwarded-For": "203.0.113.42"}
        for _ in range(10):
            r = client.get("/api/auth/whoami", headers=bad_headers)
            assert r.status_code == 401

        r_limited = client.post("/api/auth/verify", headers=bad_headers)
        assert r_limited.status_code == 429
        assert "Retry-After" in r_limited.headers

        # Different IP still works and valid login succeeds
        r_ok = client.get(
            "/api/auth/whoami",
            headers={"X-Token": "root-secret-v4", "X-Forwarded-For": "203.0.113.99"},
        )
        assert r_ok.status_code == 200
