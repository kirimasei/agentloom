"""Non-blocking SQLite WAL persistence for AgentLoom Hub."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from agentloom.protocol import infer_role


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class HubDatabase:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self.fts_enabled = False

    async def run(self, fn, *args) -> Any:
        async with self._lock:
            return await asyncio.to_thread(fn, *args)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def init_sync(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL DEFAULT '',
                    participants TEXT NOT NULL DEFAULT '[]',
                    round_count INTEGER NOT NULL DEFAULT 0,
                    is_closed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_activity TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    mentions TEXT NOT NULL DEFAULT '[]',
                    timestamp TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    token_hash TEXT UNIQUE NOT NULL,
                    token_prefix TEXT NOT NULL,
                    allowed_agents TEXT NOT NULL DEFAULT '["*"]',
                    created_at TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    uploader TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    requester TEXT NOT NULL,
                    target_agent TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    decided_by TEXT NOT NULL DEFAULT '',
                    decision_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    decided_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS thread_settings (
                    thread_id TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    settings TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (thread_id, agent)
                );
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT 'global',
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT NOT NULL DEFAULT '',
                    thread_id TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    thread_id TEXT,
                    uploader TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    received INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "role" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN role TEXT NOT NULL DEFAULT ''")
            if "meta" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, id)")
            tok_cols = {row[1] for row in conn.execute("PRAGMA table_info(tokens)").fetchall()}
            if "kind" not in tok_cols:
                # '' = legacy (operators are treated as humans, workers as agents); 'human' | 'agent'
                conn.execute("ALTER TABLE tokens ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            thr_cols = {row[1] for row in conn.execute("PRAGMA table_info(threads)").fetchall()}
            for col, ddl in (
                ("category", "TEXT NOT NULL DEFAULT ''"),
                ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                ("topic_source", "TEXT NOT NULL DEFAULT ''"),
                ("usage", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if col not in thr_cols:
                    conn.execute(f"ALTER TABLE threads ADD COLUMN {col} {ddl}")
            mem_cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
            for col, ddl in (
                ("revision", "INTEGER NOT NULL DEFAULT 1"),
                ("superseded_by", "TEXT NOT NULL DEFAULT ''"),
                ("history", "TEXT NOT NULL DEFAULT '[]'"),
                ("use_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_used_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in mem_cols:
                    conn.execute(f"ALTER TABLE memories ADD COLUMN {col} {ddl}")
            apr_cols = {row[1] for row in conn.execute("PRAGMA table_info(approvals)").fetchall()}
            if "decider_kind" not in apr_cols:
                conn.execute("ALTER TABLE approvals ADD COLUMN decider_kind TEXT NOT NULL DEFAULT ''")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_profiles (
                    name TEXT PRIMARY KEY,
                    overrides TEXT NOT NULL DEFAULT '{}',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS node_defaults (
                    agent TEXT PRIMARY KEY,
                    settings TEXT NOT NULL DEFAULT '{}',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_grants (
                    thread_id TEXT PRIMARY KEY,
                    approvers TEXT NOT NULL DEFAULT '[]',
                    expires_at REAL NOT NULL DEFAULT 0,
                    max_decisions INTEGER NOT NULL DEFAULT 0,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_hash ON tokens(token_hash)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_thread ON artifacts(thread_id, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, updated_at)")
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
                    "title, content, id UNINDEXED, tokenize='trigram')"
                )
                self.fts_enabled = True
            except sqlite3.OperationalError:
                self.fts_enabled = False
            # Approvals left pending by a previous hub process can no longer be answered.
            conn.execute(
                "UPDATE approvals SET status='expired', decided_at=? WHERE status='pending'",
                (_now(),),
            )
            conn.commit()
        finally:
            conn.close()

    # ── threads & messages ────────────────────────────────────────────
    @staticmethod
    def _row_to_message(mr: sqlite3.Row) -> dict:
        sender = mr["sender"]
        msg = {
            "id": str(mr["id"]),
            "sender": sender,
            "role": (mr["role"] or "").strip() or infer_role(sender),
            "content": mr["content"],
            "mentions": _loads(mr["mentions"], []),
            "timestamp": mr["timestamp"],
        }
        keys = mr.keys()
        if "meta" in keys:
            meta = _loads(mr["meta"], {})
            if meta:
                msg["meta"] = meta
        return msg

    def load_threads_sync(self, tail: int = 300) -> list[dict]:
        """Load every thread's metadata, its message count, ACL facts and the last ``tail`` messages."""
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM threads ORDER BY last_activity DESC").fetchall()
            result = []
            for row in rows:
                tid = row["id"]
                count = conn.execute("SELECT COUNT(*) FROM messages WHERE thread_id=?", (tid,)).fetchone()[0]
                facts = conn.execute(
                    "SELECT sender, role, mentions FROM messages WHERE thread_id=?", (tid,)
                ).fetchall()
                agent_senders = set()
                mentioned = set()
                for fr in facts:
                    role = (fr["role"] or "").strip() or infer_role(fr["sender"])
                    if role == "agent":
                        agent_senders.add(fr["sender"])
                    mentioned.update(_loads(fr["mentions"], []))
                msg_rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM messages WHERE thread_id=? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (tid, max(1, tail)),
                ).fetchall()
                result.append(
                    {
                        "id": tid,
                        "topic": row["topic"],
                        "participants": _loads(row["participants"], []),
                        "round_count": row["round_count"],
                        "is_closed": bool(row["is_closed"]),
                        "created_at": row["created_at"],
                        "last_activity": row["last_activity"],
                        "message_count": count,
                        "agent_senders": sorted(agent_senders),
                        "mentioned": sorted(mentioned),
                        "category": (row["category"] if "category" in row.keys() else "") or "",
                        "pinned": bool(row["pinned"]) if "pinned" in row.keys() else False,
                        "topic_source": (row["topic_source"] if "topic_source" in row.keys() else "") or "",
                        "usage": _loads(row["usage"], {}) if "usage" in row.keys() else {},
                        "messages": [self._row_to_message(mr) for mr in msg_rows],
                    }
                )
            return result
        finally:
            conn.close()

    def get_messages_from_sync(self, thread_id: str, offset: int, limit: int = 1000) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM messages WHERE thread_id=? ORDER BY id ASC LIMIT ? OFFSET ?",
                (thread_id, max(1, limit), max(0, offset)),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]
        finally:
            conn.close()

    def get_messages_before_sync(self, thread_id: str, before_id: int, limit: int) -> tuple[list[dict], bool]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM messages WHERE thread_id=? AND id<? ORDER BY id DESC LIMIT ?",
                (thread_id, before_id, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            rows = list(reversed(rows[:limit]))
            return [self._row_to_message(r) for r in rows], has_more
        finally:
            conn.close()

    def search_messages_sync(self, query: str, thread_ids: Optional[list[str]] = None, limit: int = 50) -> list[dict]:
        conn = self._connect()
        try:
            like = f"%{query}%"
            if thread_ids is not None:
                if not thread_ids:
                    return []
                marks = ",".join("?" for _ in thread_ids)
                rows = conn.execute(
                    f"SELECT * FROM messages WHERE content LIKE ? AND thread_id IN ({marks}) ORDER BY id DESC LIMIT ?",
                    (like, *thread_ids, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE content LIKE ? ORDER BY id DESC LIMIT ?", (like, limit)
                ).fetchall()
            out = []
            for r in rows:
                m = self._row_to_message(r)
                m["thread_id"] = r["thread_id"]
                m.pop("meta", None)
                out.append(m)
            return out
        finally:
            conn.close()

    def save_thread_sync(self, thread_snap: tuple) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO threads (id, topic, participants, round_count, is_closed, created_at, last_activity,
                                     category, pinned, topic_source, usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    topic=excluded.topic,
                    participants=excluded.participants,
                    round_count=excluded.round_count,
                    is_closed=excluded.is_closed,
                    last_activity=excluded.last_activity,
                    category=excluded.category,
                    pinned=excluded.pinned,
                    topic_source=excluded.topic_source,
                    usage=excluded.usage
                """,
                thread_snap,
            )
            conn.commit()
        finally:
            conn.close()

    def save_thread_and_message_sync(self, thread_snap: tuple, thread_id: str, msg_obj: dict) -> str:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO threads (id, topic, participants, round_count, is_closed, created_at, last_activity,
                                     category, pinned, topic_source, usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    topic=excluded.topic,
                    participants=excluded.participants,
                    round_count=excluded.round_count,
                    is_closed=excluded.is_closed,
                    last_activity=excluded.last_activity,
                    category=excluded.category,
                    pinned=excluded.pinned,
                    topic_source=excluded.topic_source,
                    usage=excluded.usage
                """,
                thread_snap,
            )
            cur = conn.execute(
                """
                INSERT INTO messages (thread_id, sender, role, content, mentions, timestamp, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    msg_obj["sender"],
                    msg_obj.get("role", infer_role(msg_obj["sender"])),
                    msg_obj["content"],
                    json.dumps(msg_obj["mentions"], ensure_ascii=False),
                    msg_obj["timestamp"],
                    json.dumps(msg_obj.get("meta") or {}, ensure_ascii=False, default=str),
                ),
            )
            msg_id = str(cur.lastrowid)
            conn.commit()
            return msg_id
        finally:
            conn.close()

    def delete_thread_sync(self, thread_id: str) -> list[str]:
        """Delete a thread with its messages/settings/approvals; returns artifact ids to remove from disk."""
        conn = self._connect()
        try:
            arts = [r[0] for r in conn.execute("SELECT id FROM artifacts WHERE thread_id=?", (thread_id,)).fetchall()]
            conn.execute("DELETE FROM messages WHERE thread_id=?", (thread_id,))
            conn.execute("DELETE FROM thread_settings WHERE thread_id=?", (thread_id,))
            conn.execute("DELETE FROM approvals WHERE thread_id=?", (thread_id,))
            conn.execute("DELETE FROM artifacts WHERE thread_id=?", (thread_id,))
            conn.execute("DELETE FROM threads WHERE id=?", (thread_id,))
            conn.commit()
            return arts
        finally:
            conn.close()

    # ── per-thread agent settings ─────────────────────────────────────
    def get_thread_settings_sync(self, thread_id: str) -> dict[str, dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT agent, settings FROM thread_settings WHERE thread_id=?", (thread_id,)).fetchall()
            return {r["agent"]: _loads(r["settings"], {}) for r in rows}
        finally:
            conn.close()

    def load_all_thread_settings_sync(self) -> dict[str, dict[str, dict]]:
        conn = self._connect()
        try:
            out: dict[str, dict[str, dict]] = {}
            for r in conn.execute("SELECT thread_id, agent, settings FROM thread_settings").fetchall():
                out.setdefault(r["thread_id"], {})[r["agent"]] = _loads(r["settings"], {})
            return out
        finally:
            conn.close()

    def put_thread_settings_sync(self, thread_id: str, agent: str, settings: dict) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO thread_settings (thread_id, agent, settings, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(thread_id, agent) DO UPDATE SET settings=excluded.settings, updated_at=excluded.updated_at
                """,
                (thread_id, agent, json.dumps(settings, ensure_ascii=False), _now()),
            )
            conn.commit()
        finally:
            conn.close()

    # ── Token Persistence ─────────────────────────────────────────────
    def insert_token_sync(
        self,
        token_id: str,
        name: str,
        role: str,
        token_hash: str,
        token_prefix: str,
        allowed_agents: list[str],
        kind: str = "",
    ) -> dict:
        created_at = _now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO tokens (id, name, role, token_hash, token_prefix, allowed_agents, created_at, revoked, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    token_id, name, role, token_hash, token_prefix,
                    json.dumps(allowed_agents, ensure_ascii=False), created_at, kind,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": token_id,
            "name": name,
            "role": role,
            "token_prefix": token_prefix,
            "allowed_agents": allowed_agents,
            "created_at": created_at,
            "revoked": False,
            "kind": kind,
        }

    def list_tokens_sync(self) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, name, role, token_prefix, allowed_agents, created_at, revoked, kind FROM tokens ORDER BY created_at DESC"
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "role": r["role"],
                    "token_prefix": r["token_prefix"],
                    "allowed_agents": _loads(r["allowed_agents"], ["*"]),
                    "created_at": r["created_at"],
                    "revoked": bool(r["revoked"]),
                    "kind": r["kind"] or "",
                }
                for r in rows
            ]
        finally:
            conn.close()

    def find_token_by_hash_sync(self, token_hash: str) -> Optional[dict]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, name, role, token_prefix, allowed_agents, created_at, revoked, kind FROM tokens WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if not row or row["revoked"]:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "role": row["role"],
                "token_prefix": row["token_prefix"],
                "allowed_agents": _loads(row["allowed_agents"], ["*"]),
                "created_at": row["created_at"],
                "revoked": bool(row["revoked"]),
                "kind": row["kind"] or "",
            }
        finally:
            conn.close()

    def set_token_kind_sync(self, token_id: str, kind: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("UPDATE tokens SET kind=? WHERE id=?", (kind, token_id))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ── Agent display profiles (admin overrides, win over worker-reported meta) ──
    def load_agent_profiles_sync(self) -> dict[str, dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT name, overrides FROM agent_profiles").fetchall()
            return {r["name"]: _loads(r["overrides"], {}) for r in rows}
        finally:
            conn.close()

    def save_agent_profile_sync(self, name: str, overrides: dict, updated_by: str = "") -> None:
        conn = self._connect()
        try:
            if overrides:
                conn.execute(
                    """
                    INSERT INTO agent_profiles (name, overrides, updated_by, updated_at) VALUES (?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET overrides=excluded.overrides,
                        updated_by=excluded.updated_by, updated_at=excluded.updated_at
                    """,
                    (name, json.dumps(overrides, ensure_ascii=False), updated_by, _now()),
                )
            else:
                conn.execute("DELETE FROM agent_profiles WHERE name=?", (name,))
            conn.commit()
        finally:
            conn.close()

    # ── Per-node default settings (model / effort / permission mode) ─────
    def load_node_defaults_sync(self) -> dict[str, dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT agent, settings FROM node_defaults").fetchall()
            return {r["agent"]: _loads(r["settings"], {}) for r in rows}
        finally:
            conn.close()

    def save_node_defaults_sync(self, agent: str, settings: dict, updated_by: str = "") -> None:
        conn = self._connect()
        try:
            if settings:
                conn.execute(
                    """
                    INSERT INTO node_defaults (agent, settings, updated_by, updated_at) VALUES (?, ?, ?, ?)
                    ON CONFLICT(agent) DO UPDATE SET settings=excluded.settings,
                        updated_by=excluded.updated_by, updated_at=excluded.updated_at
                    """,
                    (agent, json.dumps(settings, ensure_ascii=False), updated_by, _now()),
                )
            else:
                conn.execute("DELETE FROM node_defaults WHERE agent=?", (agent,))
            conn.commit()
        finally:
            conn.close()

    # ── Agent-to-agent approval grants (per thread, set by humans) ──────
    def _row_to_grant(self, r: sqlite3.Row) -> dict:
        return {
            "thread_id": r["thread_id"],
            "approvers": _loads(r["approvers"], []),
            "expires_at": float(r["expires_at"] or 0),
            "max_decisions": int(r["max_decisions"] or 0),
            "used": int(r["used"] or 0),
            "created_by": r["created_by"],
            "created_at": r["created_at"],
        }

    def load_approval_grants_sync(self) -> dict[str, dict]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM approval_grants").fetchall()
            return {r["thread_id"]: self._row_to_grant(r) for r in rows}
        finally:
            conn.close()

    def save_approval_grant_sync(self, grant: dict) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO approval_grants (thread_id, approvers, expires_at, max_decisions, used, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET approvers=excluded.approvers, expires_at=excluded.expires_at,
                    max_decisions=excluded.max_decisions, used=excluded.used,
                    created_by=excluded.created_by, created_at=excluded.created_at
                """,
                (
                    grant["thread_id"],
                    json.dumps(grant.get("approvers") or [], ensure_ascii=False),
                    float(grant.get("expires_at") or 0),
                    int(grant.get("max_decisions") or 0),
                    int(grant.get("used") or 0),
                    grant.get("created_by") or "",
                    grant.get("created_at") or _now(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def delete_approval_grant_sync(self, thread_id: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM approval_grants WHERE thread_id=?", (thread_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def revoke_token_sync(self, token_id: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("UPDATE tokens SET revoked=1 WHERE id=? AND revoked=0", (token_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ── Artifact Persistence ──────────────────────────────────────────
    @staticmethod
    def _row_to_artifact(r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "thread_id": r["thread_id"],
            "uploader": r["uploader"],
            "filename": r["filename"],
            "content_type": r["content_type"],
            "size_bytes": r["size_bytes"],
            "sha256": r["sha256"],
            "created_at": r["created_at"],
            "download_url": f"/api/artifacts/{r['id']}/download",
        }

    def insert_artifact_sync(
        self,
        artifact_id: str,
        thread_id: Optional[str],
        uploader: str,
        filename: str,
        content_type: str,
        size_bytes: int,
        sha256: str,
    ) -> dict:
        created_at = _now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO artifacts (id, thread_id, uploader, filename, content_type, size_bytes, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (artifact_id, thread_id, uploader, filename, content_type, size_bytes, sha256, created_at),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": artifact_id,
            "thread_id": thread_id,
            "uploader": uploader,
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "created_at": created_at,
            "download_url": f"/api/artifacts/{artifact_id}/download",
        }

    def list_artifacts_sync(self, thread_id: Optional[str] = None, limit: int = 500) -> list[dict]:
        conn = self._connect()
        try:
            if thread_id:
                rows = conn.execute(
                    "SELECT * FROM artifacts WHERE thread_id=? ORDER BY created_at DESC LIMIT ?",
                    (thread_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM artifacts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._row_to_artifact(r) for r in rows]
        finally:
            conn.close()

    def get_artifact_sync(self, artifact_id: str) -> Optional[dict]:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            return self._row_to_artifact(r) if r else None
        finally:
            conn.close()

    def delete_artifact_sync(self, artifact_id: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ── Chunked uploads ───────────────────────────────────────────────
    @staticmethod
    def _row_to_upload(r: sqlite3.Row) -> dict:
        return {k: r[k] for k in r.keys()}

    def insert_upload_sync(self, rec: dict) -> dict:
        now = _now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO uploads (id, filename, content_type, thread_id, uploader, size, received, sha256, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (rec["id"], rec["filename"], rec["content_type"], rec.get("thread_id"), rec["uploader"],
                 int(rec["size"]), rec.get("sha256") or "", now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return {**rec, "received": 0, "created_at": now, "updated_at": now}

    def get_upload_sync(self, upload_id: str) -> Optional[dict]:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM uploads WHERE id=?", (upload_id,)).fetchone()
            return self._row_to_upload(r) if r else None
        finally:
            conn.close()

    def set_upload_received_sync(self, upload_id: str, received: int) -> None:
        conn = self._connect()
        try:
            conn.execute("UPDATE uploads SET received=?, updated_at=? WHERE id=?", (received, _now(), upload_id))
            conn.commit()
        finally:
            conn.close()

    def delete_upload_sync(self, upload_id: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM uploads WHERE id=?", (upload_id,))
            conn.commit()
        finally:
            conn.close()

    def stale_uploads_sync(self, older_than_iso: str) -> list[str]:
        conn = self._connect()
        try:
            return [r[0] for r in conn.execute("SELECT id FROM uploads WHERE updated_at < ?", (older_than_iso,)).fetchall()]
        finally:
            conn.close()

    # ── Memories ──────────────────────────────────────────────────────
    @staticmethod
    def _row_to_memory(r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "scope": r["scope"],
            "title": r["title"],
            "content": r["content"],
            "tags": _loads(r["tags"], []),
            "created_by": r["created_by"],
            "thread_id": r["thread_id"],
            "pinned": bool(r["pinned"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "revision": int(r["revision"]) if "revision" in r.keys() else 1,
            "superseded_by": (r["superseded_by"] if "superseded_by" in r.keys() else "") or "",
            "history": _loads(r["history"], []) if "history" in r.keys() else [],
            "use_count": int(r["use_count"]) if "use_count" in r.keys() else 0,
            "last_used_at": (r["last_used_at"] if "last_used_at" in r.keys() else "") or "",
        }

    def _fts_sync(self, conn: sqlite3.Connection, mem_id: str, title: str, content: str, delete_only: bool = False) -> None:
        if not self.fts_enabled:
            return
        conn.execute("DELETE FROM memories_fts WHERE id=?", (mem_id,))
        if not delete_only:
            conn.execute("INSERT INTO memories_fts (title, content, id) VALUES (?, ?, ?)", (title, content, mem_id))

    def insert_memory_sync(self, rec: dict) -> dict:
        now = _now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO memories (id, scope, title, content, tags, created_by, thread_id, pinned, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rec["id"], rec["scope"], rec.get("title") or "", rec["content"], json.dumps(rec.get("tags") or [], ensure_ascii=False),
                 rec.get("created_by") or "", rec.get("thread_id"), 1 if rec.get("pinned") else 0, now, now),
            )
            self._fts_sync(conn, rec["id"], rec.get("title") or "", rec["content"])
            conn.commit()
            r = conn.execute("SELECT * FROM memories WHERE id=?", (rec["id"],)).fetchone()
            return self._row_to_memory(r)
        finally:
            conn.close()

    def update_memory_sync(self, mem_id: str, fields: dict, updated_by: str = "") -> Optional[dict]:
        """Update fields; a changed title/content bumps ``revision`` and keeps the old version in ``history``."""
        allowed = {
            k: v for k, v in fields.items() if k in ("scope", "title", "content", "tags", "pinned", "superseded_by")
        }
        conn = self._connect()
        try:
            prev = conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
            if prev is not None and (
                ("content" in allowed and allowed["content"] != prev["content"])
                or ("title" in allowed and allowed["title"] != prev["title"])
            ):
                hist = _loads(prev["history"], []) if "history" in prev.keys() else []
                hist.insert(0, {"title": prev["title"], "content": prev["content"][:4000], "updated_at": prev["updated_at"], "by": updated_by})
                allowed["history"] = hist[:10]
                allowed["revision"] = (int(prev["revision"]) if "revision" in prev.keys() else 1) + 1
            if allowed:
                sets = []
                vals: list[Any] = []
                for k, v in allowed.items():
                    sets.append(f"{k}=?")
                    if k in ("tags", "history"):
                        vals.append(json.dumps(v or [], ensure_ascii=False))
                    elif k == "pinned":
                        vals.append(1 if v else 0)
                    else:
                        vals.append(v)
                sets.append("updated_at=?")
                vals.append(_now())
                vals.append(mem_id)
                conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id=?", tuple(vals))
            r = conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
            if not r:
                return None
            self._fts_sync(conn, mem_id, r["title"], r["content"])
            conn.commit()
            return self._row_to_memory(r)
        finally:
            conn.close()

    def mark_memories_used_sync(self, ids: list[str]) -> None:
        if not ids:
            return
        conn = self._connect()
        try:
            conn.executemany(
                "UPDATE memories SET use_count=use_count+1, last_used_at=? WHERE id=?", [(_now(), i) for i in ids]
            )
            conn.commit()
        finally:
            conn.close()

    def find_memory_by_title_sync(self, scope: str, title: str) -> Optional[dict]:
        """Latest memory with exactly this scope + title (used to update instead of duplicating)."""
        conn = self._connect()
        try:
            r = conn.execute(
                "SELECT * FROM memories WHERE scope=? AND title=? AND superseded_by='' ORDER BY updated_at DESC LIMIT 1",
                (scope, title),
            ).fetchone()
            return self._row_to_memory(r) if r else None
        finally:
            conn.close()

    def delete_memory_sync(self, mem_id: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM memories WHERE id=?", (mem_id,))
            self._fts_sync(conn, mem_id, "", "", delete_only=True)
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def get_memory_sync(self, mem_id: str) -> Optional[dict]:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
            return self._row_to_memory(r) if r else None
        finally:
            conn.close()

    def list_memories_sync(
        self,
        scopes: Optional[list[str]] = None,
        query: str = "",
        limit: int = 100,
        include_superseded: bool = False,
    ) -> list[dict]:
        conn = self._connect()
        try:
            params: list[Any] = []
            clauses: list[str] = [] if include_superseded else ["m.superseded_by=''"]
            if scopes:
                clauses.append("m.scope IN (" + ",".join("?" for _ in scopes) + ")")
                params.extend(scopes)
            q = (query or "").strip()
            if q:
                if self.fts_enabled and len(q) >= 3:
                    clauses.append("m.id IN (SELECT id FROM memories_fts WHERE memories_fts MATCH ?)")
                    params.append('"' + q.replace('"', '""') + '"')
                else:
                    clauses.append("(m.title LIKE ? OR m.content LIKE ?)")
                    params.extend([f"%{q}%", f"%{q}%"])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"SELECT m.* FROM memories m {where} ORDER BY m.pinned DESC, m.updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]
        finally:
            conn.close()

    # ── Approval Persistence ──────────────────────────────────────────
    def _row_to_approval(self, r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "thread_id": r["thread_id"],
            "requester": r["requester"],
            "target_agent": r["target_agent"],
            "action": r["action"],
            "summary": r["summary"],
            "payload": _loads(r["payload"], {}),
            "status": r["status"],
            "decided_by": r["decided_by"],
            "decider_kind": (r["decider_kind"] if "decider_kind" in r.keys() else "") or "",
            "decision_note": r["decision_note"],
            "created_at": r["created_at"],
            "decided_at": r["decided_at"],
        }

    def insert_approval_sync(
        self,
        approval_id: str,
        thread_id: Optional[str],
        requester: str,
        target_agent: str,
        action: str,
        summary: str,
        payload: Optional[dict] = None,
    ) -> dict:
        created_at = _now()
        payload_json = json.dumps(payload or {}, ensure_ascii=False, default=str)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO approvals (id, thread_id, requester, target_agent, action, summary, payload, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (approval_id, thread_id, requester, target_agent, action, summary, payload_json, created_at),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": approval_id,
            "thread_id": thread_id,
            "requester": requester,
            "target_agent": target_agent,
            "action": action,
            "summary": summary,
            "payload": payload or {},
            "status": "pending",
            "decided_by": "",
            "decider_kind": "",
            "decision_note": "",
            "created_at": created_at,
            "decided_at": "",
        }

    def list_approvals_sync(
        self,
        status: Optional[str] = None,
        thread_id: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict]:
        conn = self._connect()
        try:
            clauses = []
            params: list[Any] = []
            if status:
                clauses.append("status=?")
                params.append(status)
            if thread_id:
                clauses.append("thread_id=?")
                params.append(thread_id)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_approval(r) for r in rows]
        finally:
            conn.close()

    def get_approval_sync(self, approval_id: str) -> Optional[dict]:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            return self._row_to_approval(r) if r else None
        finally:
            conn.close()

    def decide_approval_sync(
        self,
        approval_id: str,
        decision: str,
        decided_by: str,
        note: str = "",
        decider_kind: str = "",
    ) -> Optional[dict]:
        decided_at = _now()
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                UPDATE approvals
                SET status=?, decided_by=?, decision_note=?, decided_at=?, decider_kind=?
                WHERE id=? AND status='pending'
                """,
                (decision, decided_by, note, decided_at, decider_kind, approval_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            r = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            return self._row_to_approval(r) if r else None
        finally:
            conn.close()
