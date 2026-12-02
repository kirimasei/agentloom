#!/usr/bin/env python3
"""Minimal fake of the Claude Code stream-json control protocol for tests.

Message triggers:
  TOOL:<command>   -> Bash tool call (hook + can_use_tool round trips)
  READ:<path>      -> Read tool call
  SLOW             -> stream 200 deltas slowly (interruptible)
  BIG              -> 300k character answer
  CRASH            -> exit(3) mid-turn
otherwise echoes the message.
"""

import json
import os
import sys
import threading
import time
import uuid

args = sys.argv[1:]


def opt(name, default=""):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return default


resume = opt("--resume")
if resume == "missing":
    sys.stderr.write(f"No conversation found with session ID: {resume}\n")
    sys.stderr.flush()
    sys.exit(1)
session_id = resume or opt("--session-id") or str(uuid.uuid4())
model = opt("--model", "fake-model")
mode = opt("--permission-mode", "default")
if mode == "manual":
    mode = "default"

if "--input-format" not in args:
    # one-shot `claude -p` (aux tasks): read the prompt from stdin, print a plain-text answer
    prompt = sys.stdin.read()
    if "标题" in prompt:
        print('"续签证书流程"。' if "续签" in prompt else '"测试会话标题"')
    elif "摘要" in prompt:
        print("摘要：本对话讨论了" + prompt.split("\n\n", 1)[-1][:40].replace("\n", " "))
    else:
        print("ok")
    sys.exit(0)

lock = threading.Lock()
pending = {}
hooks = []
interrupted = threading.Event()
inbox = []
inbox_cv = threading.Condition()


def out(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def control(request, timeout=60):
    rid = uuid.uuid4().hex
    ev = threading.Event()
    pending[rid] = [ev, None]
    out({"type": "control_request", "request_id": rid, "request": request})
    ev.wait(timeout)
    return pending.pop(rid)[1] or {}


def reader():
    global model, mode
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except Exception:
            continue
        t = msg.get("type")
        if t == "control_response":
            resp = msg.get("response", {})
            slot = pending.get(resp.get("request_id"))
            if slot:
                slot[1] = resp.get("response")
                slot[0].set()
        elif t == "control_request":
            req = msg.get("request", {})
            st = req.get("subtype")
            rid = msg.get("request_id")
            body = {}
            if st == "initialize":
                for matcher in ((req.get("hooks") or {}).get("PreToolUse") or []):
                    hooks.extend(matcher.get("hookCallbackIds") or [])
                body = {"commands": []}
            elif st == "interrupt":
                interrupted.set()
                body = {"still_queued": []}
            elif st == "set_model":
                model = req.get("model")
                body = {"model": model}
            elif st == "set_permission_mode":
                mode = req.get("mode")
                body = {"mode": mode}
            out({"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": body}})
        elif t == "user":
            with inbox_cv:
                inbox.append(msg)
                inbox_cv.notify()
    with inbox_cv:
        inbox.append(None)
        inbox_cv.notify()


threading.Thread(target=reader, daemon=True).start()


def text_block(text):
    out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, "parent_tool_use_id": None, "session_id": session_id})
    for i in range(0, len(text), 50):
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[i:i + 50]}}, "parent_tool_use_id": None, "session_id": session_id})
    out({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}, "parent_tool_use_id": None, "session_id": session_id})
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}, "parent_tool_use_id": None, "session_id": session_id})


def result(text, ok=True, terminal="completed"):
    ev = {
        "type": "result",
        "subtype": "success" if ok else "error_during_execution",
        "is_error": not ok,
        "session_id": session_id,
        "duration_ms": 12,
        "num_turns": 1,
        "total_cost_usd": 0.001,
        "usage": {"input_tokens": 3, "output_tokens": 5},
        "modelUsage": {model: {"inputTokens": 3, "outputTokens": 5}},
        "terminal_reason": terminal,
        "permission_denials": [],
    }
    if ok:
        ev["result"] = text
    out(ev)


def tool_call(name, tool_input, run_output):
    tid = "toolu_" + uuid.uuid4().hex[:10]
    out({"type": "stream_event", "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}}}, "parent_tool_use_id": None, "session_id": session_id})
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": tool_input}]}, "parent_tool_use_id": None, "session_id": session_id})
    for cb in hooks:
        resp = control({"subtype": "hook_callback", "callback_id": cb, "tool_use_id": tid, "input": {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": tool_input, "tool_use_id": tid, "cwd": os.getcwd(), "permission_mode": mode}})
        hso = (resp or {}).get("hookSpecificOutput") or {}
        decision = hso.get("permissionDecision")
        if decision == "deny":
            out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "PreToolUse:" + name + " hook error: " + str(hso.get("permissionDecisionReason"))}]}, "parent_tool_use_id": None, "session_id": session_id})
            return False
        if decision == "allow":
            break
    else:
        decision = None
    if decision != "allow" and mode not in ("acceptEdits", "bypassPermissions"):
        resp = control({"subtype": "can_use_tool", "tool_name": name, "input": tool_input, "tool_use_id": tid, "permission_suggestions": [{"type": "addRules", "rules": [{"toolName": name, "ruleContent": "x *"}], "behavior": "allow", "destination": "localSettings"}]}, timeout=600)
        if resp.get("behavior") != "allow":
            out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "denied: " + str(resp.get("message"))}]}, "parent_tool_use_id": None, "session_id": session_id})
            return False
        tool_input = resp.get("updatedInput") or tool_input
    out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": False, "content": run_output(tool_input)}]}, "parent_tool_use_id": None, "session_id": session_id})
    return True


while True:
    with inbox_cv:
        while not inbox:
            inbox_cv.wait()
        msg = inbox.pop(0)
    if msg is None:
        break
    interrupted.clear()
    content = msg.get("message", {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    content = str(content or "")
    out({"type": "system", "subtype": "init", "session_id": session_id, "model": model, "permissionMode": mode, "cwd": os.getcwd(), "tools": ["Bash", "Read"]})
    out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.1}, "seven_day": {"utilization": 0.02}}}})
    if "CRASH" in content:
        text_block("about to crash")
        sys.exit(3)
    if "SLOW" in content:
        out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}, "parent_tool_use_id": None, "session_id": session_id})
        stopped = False
        for i in range(200):
            if interrupted.is_set():
                stopped = True
                break
            out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"{i} "}}, "parent_tool_use_id": None, "session_id": session_id})
            time.sleep(0.05)
        if stopped:
            out({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}, "parent_tool_use_id": None, "session_id": session_id})
            result("", ok=False, terminal="aborted_streaming")
        else:
            out({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}, "parent_tool_use_id": None, "session_id": session_id})
            result("counted")
        continue
    if content.startswith("TOOL:") or "TOOL:" in content:
        cmd = content.split("TOOL:", 1)[1].strip()
        ran = tool_call("Bash", {"command": cmd, "description": "run"}, lambda i: "ran " + i.get("command", ""))
        text_block("tool ok" if ran else "tool blocked")
        result("tool ok" if ran else "tool blocked")
        continue
    if "READ:" in content:
        path = content.split("READ:", 1)[1].strip()
        ran = tool_call("Read", {"file_path": path}, lambda i: "content of " + i.get("file_path", ""))
        text_block("read ok" if ran else "read blocked")
        result("read ok" if ran else "read blocked")
        continue
    if "WHOAMI" in content:
        # behind the Windows node shim the session's process is our parent
        launched_pid = os.getppid() if os.environ.get("AGENTLOOM_FAKE_VIA_SHIM") else os.getpid()
        who = f"effort={opt('--effort', '')}|pid={launched_pid}"
        text_block(who)
        result(who)
        continue
    if "BIG" in content:
        big = "x" * 300000
        text_block(big)
        result(big)
        continue
    reply = f"echo[{model}|{mode}]: {content}"
    text_block(reply)
    result(reply)
