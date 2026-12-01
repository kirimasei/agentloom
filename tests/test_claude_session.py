"""Tests for the Claude Code stream-json session manager using a fake CLI."""

import asyncio
import os
import sys

import pytest

from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.claude.session import ClaudeSession, ClaudeSessionError, ResumeFailedError, SessionSpec

FAKE = os.path.join(os.path.dirname(__file__), "fake_claude.py")


def make_spec(tmp_path, **kw):
    wrapper = tmp_path / "claude"
    if not wrapper.exists():
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        wrapper.chmod(0o755)
    return SessionSpec(claude_bin=str(wrapper), cwd=str(tmp_path), **kw)


async def test_basic_turn_and_events(tmp_path):
    events = []

    async def sink(ev):
        events.append(ev)

    s = ClaudeSession(make_spec(tmp_path, model="sonnet", new_session_id="sid-1"), session_sink=sink)
    await s.start()
    try:
        r = await s.send("hello", sink=sink)
        assert r.ok and r.text == "echo[sonnet|default]: hello"
        assert r.session_id == "sid-1"
        kinds = [e["kind"] for e in events]
        assert "session" in kinds and "text" in kinds and "result" in kinds and "usage" in kinds
        # second turn in the same process
        r2 = await s.send("again")
        assert r2.text.endswith("again")
    finally:
        await s.close()
    assert not s.alive


async def test_permission_and_hook_flow(tmp_path):
    policy = ToolPolicy(deny_paths=[str(tmp_path / "secret")])
    asked = []

    async def perm(req):
        asked.append(req["tool_name"])
        return {"behavior": "allow", "updatedInput": req["input"]}

    async def hook(req):
        inp = req.get("input") or {}
        d = policy.evaluate(inp.get("tool_name"), inp.get("tool_input"), inp.get("cwd", ""))
        if d.action == "deny":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": d.reason}}
        return {}

    tools = []

    async def sink(ev):
        if ev["kind"] in ("tool_start", "tool_end"):
            tools.append(ev)

    s = ClaudeSession(make_spec(tmp_path), permission_handler=perm, hook_handler=hook)
    await s.start()
    try:
        r = await s.send("TOOL:echo hi", sink=sink)
        assert r.text == "tool ok" and asked == ["Bash"]
        assert tools[0]["kind"] == "tool_start" and tools[0]["input"]["command"] == "echo hi"
        assert tools[-1]["kind"] == "tool_end" and not tools[-1]["is_error"]
        r = await s.send(f"READ:{tmp_path}/secret/x.txt")
        assert r.text == "read blocked" and asked == ["Bash"]
    finally:
        await s.close()


async def test_interrupt_keeps_partial_text_and_session_alive(tmp_path):
    s = ClaudeSession(make_spec(tmp_path))
    await s.start()
    try:
        task = asyncio.create_task(s.send("SLOW"))
        await asyncio.sleep(0.6)
        await s.interrupt()
        r = await task
        assert r.interrupted and r.text.startswith("0 1 ")
        assert s.alive
        r2 = await s.send("after")
        assert r2.ok and r2.text.endswith("after")
    finally:
        await s.close()


async def test_watchdog_idle_timeout(tmp_path):
    s = ClaudeSession(make_spec(tmp_path))
    await s.start()
    try:
        r = await s.send("SLOW", max_duration=1)
        assert r.interrupted
    finally:
        await s.close()


async def test_live_model_and_mode_switch(tmp_path):
    s = ClaudeSession(make_spec(tmp_path, model="haiku"))
    await s.start()
    try:
        await s.set_model("opus")
        await s.set_permission_mode("acceptEdits")
        r = await s.send("x")
        assert r.text == "echo[opus|acceptEdits]: x"
    finally:
        await s.close()


async def test_crash_returns_partial(tmp_path):
    s = ClaudeSession(make_spec(tmp_path))
    await s.start()
    r = await s.send("CRASH")
    assert not r.ok and "about to crash" in r.text
    assert not s.alive
    with pytest.raises(ClaudeSessionError):
        await s.send("again")


async def test_resume_failure_detected(tmp_path):
    s = ClaudeSession(make_spec(tmp_path, resume_session_id="missing"))
    with pytest.raises(ResumeFailedError):
        await s.start(init_timeout=10)


async def test_big_output(tmp_path):
    s = ClaudeSession(make_spec(tmp_path))
    await s.start()
    try:
        r = await s.send("BIG")
        assert len(r.text) == 300000
    finally:
        await s.close()
