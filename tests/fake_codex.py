#!/usr/bin/env python3
"""Minimal fake of ``codex app-server`` (and ``codex exec``) for tests.

Wire format and message shapes follow codex-cli 0.173.0 (recorded from the real binary): newline-delimited
JSON, no "jsonrpc" field, ids are integers, notifications carry ``emittedAtMs``.

Turn triggers (anywhere in the user text):
  WHOAMI          reply with the effective model / effort / cwd / approval policy / sandbox / instructions
  CMD:<command>   command that needs approval -> "command accepted" / "command declined"
  SAFE:<command>  command Codex runs without asking
  PATCH:<path>    file change that needs approval -> "patch applied" / "patch declined"
  PLAN            plan update before the reply
  MCP             an MCP tool call
  SLOW            stream for up to 30 s until interrupted
  FAIL            retries, then fails with 401
  CRASH           exit in the middle of the turn
  (default)       reasoning, a commentary message, then a final answer "reply: <message>"
Environment: CODEX_HOME (state + request log), FAKE_CODEX_NOAUTH=1 (not logged in).
"""

import json
import os
import sys
import threading
import time
import uuid

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
HOME = os.environ.get("CODEX_HOME") or os.path.join(os.getcwd(), ".fake-codex")
os.makedirs(HOME, exist_ok=True)
THREADS_FILE = os.path.join(HOME, "threads.json")
LOG = os.path.join(HOME, "requests.jsonl")

out_lock = threading.Lock()
pending = {}  # server request id -> [event, response]
interrupts = set()
next_srv_id = [0]


def now_ms():
    return int(time.time() * 1000)


def send(msg):
    with out_lock:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def notify(method, params):
    send({"method": method, "params": params, "emittedAtMs": now_ms()})


def server_request(method, params, timeout=120):
    with out_lock:
        next_srv_id[0] += 1
        rid = next_srv_id[0]
    ev = threading.Event()
    pending[rid] = [ev, None]
    send({"id": rid, "method": method, "params": params})
    ev.wait(timeout)
    res = pending.pop(rid, [None, None])[1]
    notify("serverRequest/resolved", {"threadId": params.get("threadId"), "requestId": rid})
    return res or {}


def log_request(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"method": msg.get("method"), "params": msg.get("params")}, ensure_ascii=False) + "\n")


def load_threads():
    try:
        with open(THREADS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_threads(threads):
    with open(THREADS_FILE, "w", encoding="utf-8") as f:
        json.dump(threads, f)


threads = load_threads()
loaded = {}  # thread id -> settings for this process


def thread_obj(tid, cfg):
    return {
        "id": tid, "sessionId": tid, "forkedFromId": None, "parentThreadId": None, "preview": "", "ephemeral": False,
        "modelProvider": "openai", "model": cfg.get("model") or "gpt-6.2-sol", "reasoningEffort": None,
        "status": {"type": "idle"}, "cwd": cfg.get("cwd"), "cliVersion": "0.173.0", "originator": "agentloom",
    }


def apply_overrides(cfg, params, sandbox_key):
    for key in ("model", "effort", "cwd", "approvalPolicy", "developerInstructions"):
        if params.get(key) is not None:
            cfg[key] = params[key]
    if params.get(sandbox_key) is not None:
        cfg["sandbox"] = params[sandbox_key] if isinstance(params[sandbox_key], str) else params[sandbox_key].get("type")


def item_event(method, tid, turn_id, item):
    key = "startedAtMs" if method == "item/started" else "completedAtMs"
    notify(method, {"item": item, "threadId": tid, "turnId": turn_id, key: now_ms()})


def agent_message(tid, turn_id, text, phase, stream=True):
    iid = "msg_" + uuid.uuid4().hex[:8]
    item = {"type": "agentMessage", "id": iid, "text": "", "phase": phase, "moderation": None, "memoryCitation": None,
            "delivery": None, "questions": None}
    item_event("item/started", tid, turn_id, item)
    if stream:
        for chunk in (text[: len(text) // 2], text[len(text) // 2 :]):
            if chunk:
                notify("item/agentMessage/delta", {"threadId": tid, "turnId": turn_id, "itemId": iid, "delta": chunk})
    item_event("item/completed", tid, turn_id, dict(item, text=text))


def usage(tid, turn_id, n):
    last = {"totalTokens": 150 + n, "inputTokens": 100 + n, "cachedInputTokens": 40, "cacheWriteInputTokens": 0,
            "outputTokens": 50, "reasoningOutputTokens": 10}
    total = dict(last, totalTokens=1000 + n)
    notify("thread/tokenUsage/updated", {"threadId": tid, "turnId": turn_id,
                                          "tokenUsage": {"total": total, "last": last, "modelContextWindow": 400000}})


def complete(tid, turn_id, status, error=None, started=None):
    turn = {"id": turn_id, "rootTurnId": turn_id, "items": [], "itemsView": "notLoaded", "status": status,
            "error": error, "startedAt": int(started or time.time()), "completedAt": int(time.time()), "durationMs": 1234}
    notify("thread/status/changed", {"threadId": tid, "status": {"type": "idle"}})
    notify("turn/completed", {"threadId": tid, "turn": turn})


def run_turn(tid, turn_id, text):
    cfg = loaded[tid]
    started = time.time()
    notify("thread/status/changed", {"threadId": tid, "status": {"type": "active", "activeFlags": []}})
    notify("turn/started", {"threadId": tid, "turn": {"id": turn_id, "rootTurnId": turn_id, "items": [], "itemsView": "notLoaded",
                                                      "status": "inProgress", "error": None, "startedAt": int(started),
                                                      "completedAt": None, "durationMs": None}})
    user = {"type": "userMessage", "id": "u_" + uuid.uuid4().hex[:6], "clientId": None,
            "content": [{"type": "text", "text": text, "text_elements": []}]}
    item_event("item/started", tid, turn_id, user)
    item_event("item/completed", tid, turn_id, user)
    message = text.split("的消息]\n", 1)[-1].strip()

    if "CRASH" in message:
        os._exit(3)
    if "FAIL" in message:
        err = {"message": "unexpected status 401 Unauthorized: Missing bearer or basic authentication in header",
               "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}}, "additionalDetails": None, "misalignment": None}
        for i in (1, 2):
            notify("error", {"error": dict(err, message=f"Reconnecting... {i}/5"), "willRetry": True, "threadId": tid, "turnId": turn_id})
        notify("error", {"error": err, "willRetry": False, "threadId": tid, "turnId": turn_id})
        complete(tid, turn_id, "failed", err, started)
        return
    if "SLOW" in message:
        iid = "msg_slow"
        item_event("item/started", tid, turn_id, {"type": "agentMessage", "id": iid, "text": "", "phase": "final_answer"})
        for i in range(300):
            if turn_id in interrupts:
                complete(tid, turn_id, "interrupted", None, started)
                return
            notify("item/agentMessage/delta", {"threadId": tid, "turnId": turn_id, "itemId": iid, "delta": f"{i} "})
            time.sleep(0.1)
        complete(tid, turn_id, "completed", None, started)
        return

    reply = None
    if "WHOAMI" in message:
        reply = (f"model={cfg.get('model') or ''}|effort={cfg.get('effort') or ''}|cwd={cfg.get('cwd')}"
                 f"|approval={cfg.get('approvalPolicy')}|sandbox={cfg.get('sandbox')}"
                 f"|instructions={'AgentLoom' in (cfg.get('developerInstructions') or '')}"
                 f"|history={'[此前的线程对话' in text}")
    elif "PLAN" in message:
        notify("turn/plan/updated", {"threadId": tid, "turnId": turn_id, "explanation": None,
                                     "plan": [{"step": "read code", "status": "completed"}, {"step": "fix bug", "status": "inProgress"}]})
        reply = "planned"
    elif "MCP" in message:
        item = {"type": "mcpToolCall", "id": "mcp_1", "server": "docs", "tool": "search", "status": "inProgress",
                "arguments": {"q": "x"}, "result": None, "error": None, "durationMs": None}
        item_event("item/started", tid, turn_id, item)
        item_event("item/completed", tid, turn_id, dict(item, status="completed",
                                                         result={"content": [{"type": "text", "text": "found it"}], "structuredContent": None, "_meta": None}))
        reply = "mcp done"
    elif "SAFE:" in message:
        command = message.split("SAFE:", 1)[1].strip().splitlines()[0]
        item = {"type": "commandExecution", "id": "cmd_safe", "command": command, "cwd": cfg.get("cwd"), "processId": None,
                "source": "agent", "status": "inProgress", "commandActions": [], "aggregatedOutput": None, "exitCode": None, "durationMs": None}
        item_event("item/started", tid, turn_id, item)
        item_event("item/completed", tid, turn_id, dict(item, status="completed", aggregatedOutput="safe output\n", exitCode=0))
        reply = "safe done"
    elif "CMD:" in message:
        command = message.split("CMD:", 1)[1].strip().splitlines()[0]
        iid = "cmd_" + uuid.uuid4().hex[:6]
        item = {"type": "commandExecution", "id": iid, "command": command, "cwd": cfg.get("cwd"), "processId": None,
                "source": "agent", "status": "inProgress", "commandActions": [], "aggregatedOutput": None, "exitCode": None, "durationMs": None}
        item_event("item/started", tid, turn_id, item)
        res = server_request("item/commandExecution/requestApproval", {
            "kind": "command", "threadId": tid, "turnId": turn_id, "itemId": iid, "startedAtMs": now_ms(),
            "environmentId": None, "reason": "needs approval", "command": command, "cwd": cfg.get("cwd"), "commandActions": []})
        ok = res.get("decision") in ("accept", "acceptForSession")
        done = dict(item, status="completed" if ok else "declined", aggregatedOutput=f"ran: {command}\n" if ok else None,
                    exitCode=0 if ok else None)
        item_event("item/completed", tid, turn_id, done)
        reply = "command accepted" if ok else "command declined"
    elif "PATCH:" in message:
        path = message.split("PATCH:", 1)[1].strip().splitlines()[0]
        iid = "patch_" + uuid.uuid4().hex[:6]
        item = {"type": "fileChange", "id": iid, "status": "inProgress",
                "changes": [{"path": path, "kind": {"type": "update", "move_path": None}, "diff": "@@ -1 +1 @@\n-old\n+new\n"}]}
        item_event("item/started", tid, turn_id, item)
        res = server_request("item/fileChange/requestApproval", {
            "threadId": tid, "turnId": turn_id, "itemId": iid, "startedAtMs": now_ms(), "reason": None, "grantRoot": None})
        ok = res.get("decision") in ("accept", "acceptForSession")
        item_event("item/completed", tid, turn_id, dict(item, status="completed" if ok else "declined"))
        reply = "patch applied" if ok else "patch declined"

    if reply is None:
        r = {"type": "reasoning", "id": "rs_1", "summary": [], "content": []}
        item_event("item/started", tid, turn_id, r)
        notify("item/reasoning/summaryTextDelta", {"threadId": tid, "turnId": turn_id, "itemId": "rs_1", "delta": "thinking about it", "summaryIndex": 0})
        item_event("item/completed", tid, turn_id, dict(r, summary=["thinking about it"]))
        agent_message(tid, turn_id, "Let me look.", "commentary")
        reply = "reply: " + message
    agent_message(tid, turn_id, reply, "final_answer")
    usage(tid, turn_id, len(message))
    notify("account/rateLimits/updated", {"rateLimits": {
        "limitId": "codex", "limitName": None, "normalModelSlug": None,
        "primary": {"usedPercent": 42.0, "windowDurationMins": 300, "resetsAt": 1796240000},
        "secondary": {"usedPercent": 7.5, "windowDurationMins": 10080, "resetsAt": 1796800000},
        "credits": None, "individualLimit": None, "spendControlReached": None, "planType": "plus", "rateLimitReachedType": None}})
    complete(tid, turn_id, "completed", None, started)


def handle(msg):
    method, params, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
    if rid is None:
        return  # client notification ("initialized")
    log_request(msg)

    def reply(result):
        send({"id": rid, "result": result})

    def error(code, message):
        send({"id": rid, "error": {"code": code, "message": message}})

    if method == "initialize":
        reply({"userAgent": f"agentloom/0.173.0 (fake) ({params['clientInfo']['name']}; {params['clientInfo']['version']})",
               "codexHome": HOME, "platformFamily": "unix", "platformOs": "linux"})
        notify("configWarning", {"summary": "fake codex", "details": None})
    elif method == "account/read":
        if os.environ.get("FAKE_CODEX_NOAUTH"):
            reply({"account": None, "userId": None, "requiresOpenaiAuth": True, "workspaceRouting": None})
        else:
            reply({"account": {"type": "chatgpt", "email": "t@example.com", "planType": "plus", "workspaceName": None},
                   "userId": "user-1", "requiresOpenaiAuth": True, "workspaceRouting": None})
    elif method == "account/rateLimits/read":
        reply({"rateLimits": {"primary": {"usedPercent": 10.0, "windowDurationMins": 300, "resetsAt": 1796240000},
                              "secondary": None, "planType": "plus", "rateLimitReachedType": None}})
    elif method == "model/list":
        reply({"data": [
            {"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "description": "Fast coding", "hidden": False,
             "isDefault": True, "supportedReasoningEfforts": [{"reasoningEffort": e, "description": ""} for e in ("low", "medium", "high")],
             "defaultReasoningEffort": "low"},
            {"id": "gpt-6-luna", "model": "gpt-6-luna", "displayName": "GPT-6-Luna", "description": "Light", "hidden": False,
             "isDefault": False, "supportedReasoningEfforts": [{"reasoningEffort": e, "description": ""} for e in ("low", "ultra")],
             "defaultReasoningEffort": "low"},
            {"id": "secret", "model": "secret", "displayName": "Hidden", "description": "", "hidden": True, "isDefault": False,
             "supportedReasoningEfforts": [], "defaultReasoningEffort": "low"},
        ], "nextCursor": None})
    elif method == "thread/start":
        tid = str(uuid.uuid4())
        cfg = {}
        apply_overrides(cfg, params, "sandbox")
        loaded[tid] = cfg
        threads[tid] = {"cwd": cfg.get("cwd")}
        save_threads(threads)
        reply({"thread": thread_obj(tid, cfg), "model": cfg.get("model") or "gpt-6.2-sol", "modelProvider": "openai",
               "cwd": cfg.get("cwd"), "approvalPolicy": cfg.get("approvalPolicy"), "sandbox": {"type": cfg.get("sandbox")},
               "reasoningEffort": None})
        notify("thread/started", {"thread": thread_obj(tid, cfg)})
    elif method == "thread/resume":
        tid = params.get("threadId")
        if tid not in threads:
            error(-32600, f"thread not found: {tid}")
            return
        cfg = loaded.setdefault(tid, {})
        apply_overrides(cfg, params, "sandbox")
        reply({"thread": thread_obj(tid, cfg), "model": cfg.get("model") or "gpt-6.2-sol", "cwd": cfg.get("cwd")})
    elif method == "turn/start":
        tid = params.get("threadId")
        if tid not in loaded:
            error(-32600, f"thread not loaded: {tid}")
            return
        apply_overrides(loaded[tid], params, "sandboxPolicy")
        turn_id = str(uuid.uuid4())
        text = "".join(i.get("text", "") for i in params.get("input") or [] if i.get("type") == "text")
        reply({"turn": {"id": turn_id, "rootTurnId": turn_id, "items": [], "itemsView": "notLoaded", "status": "inProgress",
                        "error": None, "startedAt": None, "completedAt": None, "durationMs": None}})
        threading.Thread(target=run_turn, args=(tid, turn_id, text), daemon=True).start()
    elif method == "turn/interrupt":
        interrupts.add(params.get("turnId"))
        reply({})
    else:
        error(-32600, f"Invalid request: unknown variant `{method}`")


def app_server():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" in msg and "method" not in msg:  # response to one of our server requests
            entry = pending.get(msg["id"])
            if entry:
                entry[1] = msg.get("result")
                entry[0].set()
            continue
        handle(msg)


def exec_mode(args):
    prompt = sys.stdin.read()
    out = args[args.index("-o") + 1] if "-o" in args else None
    model = args[args.index("-m") + 1] if "-m" in args else ""
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"method": "exec", "params": {"args": args, "prompt": prompt[:200]}}, ensure_ascii=False) + "\n")
    if "标题" in prompt:
        text = '"续签证书流程"。' if "续签" in prompt else f"标题（{model}）"
    elif "摘要" in prompt:
        text = "摘要：" + prompt.split("\n\n", 1)[-1][:40].replace("\n", " ")
    else:
        text = "ok"
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print("done")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv[:1] == ["exec"]:
        exec_mode(argv[1:])
    else:
        app_server()
