"""Unified CLI entry point for AgentLoom (lazy-imports optional subpackages)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from agentloom import __version__
from agentloom.protocol import build_mcp_config_snippet, sanitize_artifact_filename, to_http_url


def _cmd_hub(args: argparse.Namespace) -> None:
    try:
        import uvicorn
        from agentloom.hub.app import create_app
        from agentloom.hub.config import HubConfig
    except ImportError as exc:
        print(
            f"[agentloom] Hub dependencies not installed ({exc}). "
            'Install with: pip install "agentloom[hub]"',
            file=sys.stderr,
        )
        sys.exit(1)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = HubConfig.from_env()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.data_dir:
        cfg.data_dir = args.data_dir
    if args.admin_token:
        cfg.admin_token = args.admin_token

    app = create_app(cfg)
    print(f"AgentLoom Hub v{__version__} listening on http://{cfg.host}:{cfg.port}")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=args.log_level)


def _cmd_worker(args: argparse.Namespace) -> None:
    try:
        from agentloom.worker.adapters import create_adapter
        from agentloom.worker.runner import WorkerRunner
    except ImportError as exc:
        print(
            f"[agentloom] Worker dependencies not installed ({exc}). "
            'Install with: pip install "agentloom[worker]"',
            file=sys.stderr,
        )
        sys.exit(1)

    from agentloom.worker.service import acquire_pid_file, setup_logging

    setup_logging(verbose=args.verbose, log_file=args.log_file)
    if args.pid_file:
        acquire_pid_file(args.pid_file)
    token = (args.token or os.environ.get("AGENTLOOM_TOKEN") or "").strip()
    token_file = os.path.expanduser(args.token_file or "")
    if not token and token_file and os.path.isfile(token_file):
        # utf-8-sig: tolerate a BOM written by Windows PowerShell 5 / Notepad
        with open(token_file, "r", encoding="utf-8-sig") as f:
            token = f.read().strip()
    if not token:
        print("[agentloom] Token required! Pass --token, --token-file, or AGENTLOOM_TOKEN.", file=sys.stderr)
        sys.exit(1)

    allow_dirs: list[str] = []
    for item in (args.allow_dir or []) + [os.environ.get("AGENTLOOM_ALLOW_DIRS", "")]:
        allow_dirs.extend(x.strip() for x in (item or "").split(os.pathsep) if x.strip())
    if (args.adapter == "files" or args.file_commands) and not allow_dirs:
        print("[agentloom] --adapter files / --file-commands require at least one --allow-dir", file=sys.stderr)
        sys.exit(1)

    capabilities = [c.strip() for c in (args.capabilities or "").split(",") if c.strip()]
    approval_patterns = [p.strip() for p in (args.require_approval_patterns or "").split(",") if p.strip()]
    adapter = create_adapter(
        args.adapter,
        api_url=args.api_url,
        api_key=args.api_key,
        model=args.model,
        system_prompt=args.system_prompt,
        hermes_env=args.hermes_env,
        hermes_bin=args.hermes_bin,
        cli_command=args.cli_command,
        preset=args.cli_preset,
        timeout=args.timeout,
        idle_timeout=args.idle_timeout,
        claude_bin=args.claude_bin,
        workdir=args.workdir,
        effort=args.effort,
        permission_mode=args.permission_mode,
        state_dir=args.state_dir,
        policy_file=args.policy_file,
        max_duration=args.max_duration,
        max_live_sessions=args.max_live_sessions,
        session_idle_close=args.session_idle_close,
        add_dirs=[d for d in (args.add_dir or []) if d],
        claude_args=shlex.split(args.claude_args) if args.claude_args else [],
        yolo_policy=args.yolo_policy,
        aux_model=args.aux_model,
        codex_bin=args.codex_bin,
        codex_sandbox=args.codex_sandbox,
        codex_network=args.codex_network,
        codex_home=args.codex_home,
        prompt_via=args.cli_prompt_via,
        cli_encoding=args.cli_encoding,
        cli_cwd=args.cli_cwd,
        allow_dirs=allow_dirs,
    )
    if args.file_commands and args.adapter != "files":
        from agentloom.worker.adapters.file_ops import FileCommandRouter

        adapter = FileCommandRouter(adapter, allow_dirs)

    runner = WorkerRunner(
        name=args.name,
        server_url=args.server,
        token=token,
        adapter=adapter,
        region=args.region,
        color=args.color,
        mono=args.mono,
        capabilities=capabilities,
        approval_patterns=approval_patterns,
        approval_timeout=args.approval_timeout,
        timeout=args.timeout,
        max_concurrent=args.max_concurrent,
        dry_run=args.dry_run,
        verbose=args.verbose,
        max_artifact_mb=args.max_artifact_mb,
        artifact_inbox_dir=args.artifact_inbox_dir,
        artifact_outbox_dir=args.artifact_outbox_dir,
        auto_download_recent=args.auto_download_recent,
        max_inline_reply=args.max_inline_reply,
        upload_roots=allow_dirs,
    )
    try:
        asyncio.run(runner.connect())
    except KeyboardInterrupt:
        pass
    if runner._restart_requested:
        sys.exit(75)  # non-zero so supervisors (systemd Restart=, the Windows launcher loop) restart us


def _cmd_mcp(args: argparse.Namespace) -> None:
    from agentloom.mcp.server import run_stdio_server

    run_stdio_server(
        base_url=args.url,
        token=args.token,
        sender=args.sender,
    )


def _http_json(method: str, url: str, token: str, body: Optional[dict] = None) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {
        "X-Token": token,
        "Accept": "application/json",
        "User-Agent": f"agentloom-cli/{__version__}",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {err_text}") from exc


def _cmd_init(args: argparse.Namespace) -> None:
    base_url = to_http_url(args.url)
    token = args.token.strip()
    if args.verify:
        info = _http_json("GET", f"{base_url}/api/auth/whoami", token)
        print(
            f"# Verified principal: name={info.get('name')} role={info.get('role')} "
            f"allowed_agents={info.get('allowed_agents')}",
            file=sys.stderr,
        )
    snippet = build_mcp_config_snippet(base_url, token, sender=args.sender)
    print(json.dumps(snippet, ensure_ascii=False, indent=2))


def _cmd_token(args: argparse.Namespace) -> None:
    base_url = to_http_url(args.url)
    admin_token = (args.admin_token or os.environ.get("AGENTLOOM_ADMIN_TOKEN") or "").strip()
    if not admin_token:
        print("[agentloom] Admin token required via --admin-token or AGENTLOOM_ADMIN_TOKEN", file=sys.stderr)
        sys.exit(1)

    if args.token_action == "list":
        res = _http_json("GET", f"{base_url}/api/tokens", admin_token)
    elif args.token_action == "create":
        allowed = [x.strip() for x in args.allowed_agents.split(",") if x.strip()] if args.allowed_agents else ["*"]
        res = _http_json(
            "POST",
            f"{base_url}/api/tokens",
            admin_token,
            body={"name": args.name, "role": args.role, "allowed_agents": allowed, "kind": args.kind},
        )
    elif args.token_action == "set-kind":
        res = _http_json("PATCH", f"{base_url}/api/tokens/{args.token_id}", admin_token, body={"kind": args.kind})
    elif args.token_action == "revoke":
        res = _http_json("DELETE", f"{base_url}/api/tokens/{args.token_id}", admin_token)
    else:
        raise ValueError(f"Unsupported token action: {args.token_action}")

    print(json.dumps(res, ensure_ascii=False, indent=2))


def _admin_token_or_exit(args: argparse.Namespace) -> str:
    tok = (getattr(args, "admin_token", "") or os.environ.get("AGENTLOOM_ADMIN_TOKEN") or "").strip()
    if not tok:
        print("[agentloom] Admin token required via --admin-token or AGENTLOOM_ADMIN_TOKEN", file=sys.stderr)
        sys.exit(1)
    return tok


def _cmd_review(args: argparse.Namespace) -> None:
    """Per-thread agent cross-review grants (智能体互审)."""
    base_url = to_http_url(args.url)
    admin_token = _admin_token_or_exit(args)
    path = f"{base_url}/api/threads/{urllib.parse.quote(args.thread_id)}/agent-approvals"
    if args.review_action == "grant":
        approvers = [x.strip() for x in args.approvers.split(",") if x.strip()]
        res = _http_json(
            "PUT", path, admin_token,
            body={"approvers": approvers, "minutes": args.minutes, "max_decisions": args.max_decisions},
        )
    elif args.review_action == "revoke":
        res = _http_json("DELETE", path, admin_token)
    else:
        res = _http_json("GET", path, admin_token)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_label(args: argparse.Namespace) -> None:
    """Persistent admin display overrides for a node (survive worker reconnects and hub restarts)."""
    base_url = to_http_url(args.url)
    admin_token = _admin_token_or_exit(args)
    body = {k: getattr(args, k) for k in ("region", "color", "mono") if getattr(args, k) is not None}
    if not body:
        print("[agentloom] Nothing to change: pass --region / --color / --mono (\"\" clears an override)", file=sys.stderr)
        sys.exit(1)
    res = _http_json("PATCH", f"{base_url}/api/agents/{urllib.parse.quote(args.agent)}/meta", admin_token, body=body)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _resolve_cli_token(args: argparse.Namespace) -> str:
    tok = (getattr(args, "token", "") or os.environ.get("AGENTLOOM_TOKEN") or "").strip()
    token_file = getattr(args, "token_file", "") or ""
    if not tok and token_file and os.path.isfile(token_file):
        with open(token_file, "r", encoding="utf-8") as f:
            tok = f.read().strip()
    if not tok:
        print("[agentloom] Token required via --token, --token-file, or AGENTLOOM_TOKEN", file=sys.stderr)
        sys.exit(1)
    return tok


def _cmd_artifact(args: argparse.Namespace) -> None:
    raw_url = (getattr(args, "url", None) or os.environ.get("AGENTLOOM_URL") or "").strip()
    if not raw_url:
        print("[agentloom] Hub URL required via --url or AGENTLOOM_URL", file=sys.stderr)
        sys.exit(1)
    base_url = to_http_url(raw_url)
    token = _resolve_cli_token(args)

    if args.artifact_action == "upload":
        from agentloom.transfer import TransferError, upload_file_sync

        fpath = os.path.abspath(os.path.expanduser(args.file_path))
        if not os.path.exists(fpath):
            print(f"[agentloom] File not found: {fpath}", file=sys.stderr)
            sys.exit(1)

        def _progress(done: int, total: int) -> None:
            if total:
                print(f"\r[agentloom] uploading {done * 100 // total}% ({done}/{total} B)", end="", file=sys.stderr)

        try:
            art = upload_file_sync(
                base_url,
                token,
                fpath,
                filename=(args.filename or None),
                thread_id=(args.thread_id or "").strip() or None,
                on_progress=_progress,
            )
        except TransferError as exc:
            print(f"\n[agentloom] Upload failed: {exc}", file=sys.stderr)
            sys.exit(1)
        print("", file=sys.stderr)
        print(json.dumps({"ok": True, "artifact": art}, ensure_ascii=False, indent=2))
    elif args.artifact_action == "list":
        tid = (args.thread_id or "").strip()
        qs = f"?thread_id={urllib.request.quote(tid)}" if tid else ""
        res = _http_json("GET", f"{base_url}/api/artifacts{qs}", token)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.artifact_action == "download":
        from agentloom.transfer import download_artifact_sync

        aid = args.artifact_id.strip()
        dest = args.output or "."
        res = download_artifact_sync(base_url, token, aid, dest)
        print(json.dumps({"ok": True, "artifact_id": aid, **res}, ensure_ascii=False, indent=2))
    else:
        raise ValueError(f"Unsupported artifact action: {args.artifact_action}")


def _cmd_memory(args: argparse.Namespace) -> None:
    raw_url = (getattr(args, "url", None) or os.environ.get("AGENTLOOM_URL") or "").strip()
    if not raw_url:
        print("[agentloom] Hub URL required via --url or AGENTLOOM_URL", file=sys.stderr)
        sys.exit(1)
    base_url = to_http_url(raw_url)
    token = _resolve_cli_token(args)
    if args.memory_action == "list":
        params = {"q": args.query, "scope": args.scope, "include_superseded": "true" if args.all else ""}
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v})
        res = _http_json("GET", f"{base_url}/api/memories" + (f"?{qs}" if qs else ""), token)
    elif args.memory_action == "dedupe":
        res = _http_json(
            "POST",
            f"{base_url}/api/memories/dedupe",
            token,
            body={"dry_run": not args.apply, "threshold": args.threshold},
        )
        for g in res.get("groups") or []:
            print(
                f"# [{g['scope']}] keep {g['keep']['id']} 「{g['keep']['title']}」, supersede "
                + ", ".join(d["id"] for d in g["supersede"]),
                file=sys.stderr,
            )
        if not args.apply:
            print("# dry run — re-run with --apply to mark the duplicates as superseded", file=sys.stderr)
    elif args.memory_action == "add":
        res = _http_json(
            "POST",
            f"{base_url}/api/memories",
            token,
            body={"scope": args.scope or "global", "title": args.title or "", "content": args.content},
        )
    else:
        res = _http_json("DELETE", f"{base_url}/api/memories/{args.memory_id}", token)
    if args.memory_action == "list":
        mems = res.get("memories") or []
        scopes: dict[str, int] = {}
        for m in mems:
            scopes[m.get("scope") or "?"] = scopes.get(m.get("scope") or "?", 0) + 1
        summary = ", ".join(f"{k}={v}" for k, v in sorted(scopes.items())) or "none visible to this token"
        print(f"# hub={base_url} memories={len(mems)} ({summary})", file=sys.stderr)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentloom", description="AgentLoom multi-agent collaboration suite")
    parser.add_argument("--version", action="version", version=f"agentloom {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # hub
    p_hub = sub.add_parser("hub", help="Start the AgentLoom Hub server")
    p_hub.add_argument("--host", default=None, help="Bind host (default 0.0.0.0)")
    p_hub.add_argument("--port", type=int, default=None, help="Bind port (default 3000)")
    p_hub.add_argument("--data-dir", default=None, help="SQLite and token storage directory")
    p_hub.add_argument("--admin-token", default=None, help="Override admin token")
    p_hub.add_argument("--log-level", default="info", help="Uvicorn log level")
    p_hub.set_defaults(func=_cmd_hub)

    # worker
    p_worker = sub.add_parser("worker", help="Run an outbound remote worker node")
    p_worker.add_argument("--name", required=True, help="Unique node name (e.g. us-prod-1)")
    p_worker.add_argument("--server", required=True, help="Hub WS/HTTP URL (e.g. wss://hub.example.com/ws)")
    p_worker.add_argument(
        "--adapter",
        default="hermes",
        choices=["claude", "codex", "hermes", "openai", "qwenpaw", "cli", "echo", "files"],
        help="Backend agent adapter ('files' = model-free local file access inside --allow-dir)",
    )
    p_worker.add_argument("--token", default="", help="Worker or admin token")
    p_worker.add_argument("--token-file", default="", help="Path to file containing token")
    p_worker.add_argument("--api-url", default=None, help="Backend HTTP API base URL")
    p_worker.add_argument("--api-key", default=None, help="Backend HTTP API key")
    p_worker.add_argument("--model", default=None, help="Model (openai adapter; default model for claude adapter)")
    p_worker.add_argument("--system-prompt", default=None, help="System prompt for openai adapter")
    p_worker.add_argument("--hermes-env", default="~/.hermes/.env", help="Hermes .env file path")
    p_worker.add_argument("--hermes-bin", default="hermes", help="Hermes CLI binary")
    p_worker.add_argument("--cli-command", default=None, help="Custom CLI command template (supports {prompt})")
    p_worker.add_argument("--cli-preset", default="claude", choices=["claude", "codex", "opencode", "custom"])
    p_worker.add_argument(
        "--cli-prompt-via", default="auto", choices=["auto", "arg", "stdin"],
        help="How the cli adapter passes the prompt (auto = stdin for Windows .cmd shims / very long prompts)",
    )
    p_worker.add_argument("--cli-encoding", default="utf-8", help="Output encoding of the cli adapter's command (e.g. gbk)")
    p_worker.add_argument("--cli-cwd", default=None, help="Working directory for the cli adapter's command")
    p_worker.add_argument(
        "--allow-dir", action="append", default=[],
        help="Authorized directory for file commands / the file panel / artifact uploads "
        "(repeatable or os.pathsep-separated; also AGENTLOOM_ALLOW_DIRS). When set, uploads outside are refused.",
    )
    p_worker.add_argument(
        "--file-commands", action="store_true",
        help="Answer /ls /find /cat /get /roots lines locally before delegating to the model adapter",
    )
    p_worker.add_argument("--log-file", default=None, help="Also write logs to this rotating UTF-8 file")
    p_worker.add_argument("--pid-file", default=None, help="Refuse to start if the PID in this file is alive")
    p_worker.add_argument("--region", default="", help="Human-readable region/host label")
    p_worker.add_argument("--color", default="", help="Preferred UI hex color (e.g. #818cf8)")
    p_worker.add_argument("--mono", default="", help="2-char monogram badge for UI")
    p_worker.add_argument("--capabilities", default="", help="Comma-separated capability tags")
    p_worker.add_argument(
        "--require-approval-patterns",
        default="",
        help="Comma-separated keywords/regex requiring admin approval before execution",
    )
    p_worker.add_argument("--approval-timeout", type=int, default=1800, help="Seconds to wait for a human decision (0 = forever)")
    p_worker.add_argument("--timeout", type=int, default=0, help="Hard cap per task in seconds (0 = none)")
    p_worker.add_argument("--idle-timeout", type=int, default=0, help="Interrupt a task after N seconds without any output (0 = off)")
    p_worker.add_argument("--max-concurrent", type=int, default=2, help="Max concurrent tasks (different threads)")
    p_worker.add_argument("--dry-run", action="store_true", help="Echo received prompts without invoking backend")
    p_worker.add_argument("--verbose", action="store_true", help="Enable debug logging")
    p_worker.add_argument("--max-artifact-mb", type=int, default=4096, help="Max artifact size (MB) for worker bridge")
    p_worker.add_argument("--artifact-inbox-dir", default=None, help="Directory for auto-downloaded thread artifacts")
    p_worker.add_argument(
        "--artifact-outbox-dir", default=None, help="Scratch dir the agent may write generated files to (always uploadable)"
    )
    p_worker.add_argument("--auto-download-recent", type=int, default=10, help="Auto-download this many recent thread files")
    p_worker.add_argument("--max-inline-reply", type=int, default=200000, help="Replies longer than this are uploaded as a file")
    g_claude = p_worker.add_argument_group("claude adapter")
    g_claude.add_argument("--claude-bin", default="claude", help="Claude Code executable (keep your egress wrapper here)")
    g_claude.add_argument("--workdir", default="~", help="Default working directory for sessions")
    g_claude.add_argument("--effort", default="", help="Default effort: low|medium|high|xhigh|max")
    g_claude.add_argument(
        "--permission-mode",
        default="manual",
        choices=["manual", "acceptEdits", "yolo", "plan", "auto", "dontAsk"],
        help="Default permission mode (yolo = approve everything except policy guard rails)",
    )
    g_claude.add_argument("--state-dir", default="", help="Where thread→session state is kept")
    g_claude.add_argument("--policy-file", default="", help="JSON tool policy (extends built-in guard rails)")
    g_claude.add_argument(
        "--aux-model", default="",
        help="Model for small one-shot jobs (thread titles, summaries); default haiku (claude) / gpt-6-luna (codex)",
    )
    g_claude.add_argument(
        "--yolo-policy", default="allow", choices=["ask", "allow"],
        help="In 'yolo' mode: allow (default) = auto-approve everything except hard deny rules, recorded in the "
        "reply's audit trail; ask = keep policy-forced confirmations (risky service/system changes) for humans",
    )
    g_claude.add_argument("--max-duration", type=int, default=0, help="Interrupt a turn after N seconds (0 = never)")
    g_claude.add_argument("--max-live-sessions", type=int, default=2, help="Claude processes kept alive at once")
    g_claude.add_argument("--session-idle-close", type=int, default=1800, help="Close idle Claude processes after N seconds")
    g_claude.add_argument("--add-dir", action="append", default=[], help="Extra directory Claude may access (repeatable)")
    g_claude.add_argument("--claude-args", default="", help="Extra raw arguments passed to claude")
    g_codex = p_worker.add_argument_group(
        "codex adapter", "Also uses --workdir, --model, --effort, --permission-mode, --state-dir, --policy-file, "
        "--aux-model, --yolo-policy, --max-duration, --idle-timeout and --add-dir."
    )
    g_codex.add_argument("--codex-bin", default="codex", help="Codex CLI executable")
    g_codex.add_argument(
        "--codex-sandbox", default="workspace-write", choices=["workspace-write", "read-only", "danger-full-access"],
        help="Codex sandbox for model-generated commands (workspace-write/read-only need a working bubblewrap on Linux)",
    )
    g_codex.add_argument("--codex-network", action="store_true", help="Allow network access inside the Codex sandbox")
    g_codex.add_argument("--codex-home", default="", help="CODEX_HOME for the app-server (login state, sessions)")
    p_worker.set_defaults(func=_cmd_worker)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run zero-dependency MCP stdio server")
    p_mcp.add_argument("--url", default=None, help="Hub HTTP URL")
    p_mcp.add_argument("--token", default=None, help="Operator or admin token")
    p_mcp.add_argument("--sender", default=None, help="Sender name shown in threads")
    p_mcp.set_defaults(func=_cmd_mcp)

    # init
    p_init = sub.add_parser("init", help="Verify connectivity and print MCP config JSON")
    p_init.add_argument("--url", required=True, help="Hub HTTP URL")
    p_init.add_argument("--token", required=True, help="Operator or admin token")
    p_init.add_argument("--sender", default="local-agent", help="Local agent display name")
    p_init.add_argument("--verify", action="store_true", help="Call /api/auth/whoami to verify token")
    p_init.set_defaults(func=_cmd_init)

    # token
    p_tok = sub.add_parser("token", help="Manage Hub access tokens (admin only)")
    p_tok.add_argument("--url", required=True, help="Hub HTTP URL")
    p_tok.add_argument("--admin-token", default="", help="Admin token")
    tok_sub = p_tok.add_subparsers(dest="token_action", required=True)

    tok_list = tok_sub.add_parser("list", help="List issued tokens")
    tok_list.set_defaults(func=_cmd_token)

    tok_create = tok_sub.add_parser("create", help="Create a new operator/worker/admin token")
    tok_create.add_argument("--name", required=True, help="Human-friendly label")
    tok_create.add_argument("--role", default="operator", choices=["admin", "operator", "worker"])
    tok_create.add_argument("--allowed-agents", default="*", help="Comma-separated node whitelist or *")
    tok_create.add_argument(
        "--kind", default="", choices=["", "human", "agent"],
        help="Mark AI-agent tokens (e.g. MCP clients) as 'agent' so approval decisions follow the grant rules",
    )
    tok_create.set_defaults(func=_cmd_token)

    tok_kind = tok_sub.add_parser("set-kind", help="Mark an existing token as human or agent")
    tok_kind.add_argument("token_id", help="Token ID (tok_...)")
    tok_kind.add_argument("kind", choices=["human", "agent", ""])
    tok_kind.set_defaults(func=_cmd_token)

    tok_revoke = tok_sub.add_parser("revoke", help="Revoke a token by ID")
    tok_revoke.add_argument("token_id", help="Token ID to revoke")
    tok_revoke.set_defaults(func=_cmd_token)

    # review (agent-to-agent approvals)
    p_rev = sub.add_parser("review", help="Per-thread agent cross-review grants (admin only)")
    p_rev.add_argument("--url", required=True, help="Hub HTTP URL")
    p_rev.add_argument("--admin-token", default="", help="Admin token (or AGENTLOOM_ADMIN_TOKEN)")
    rev_sub = p_rev.add_subparsers(dest="review_action", required=True)
    rev_grant = rev_sub.add_parser("grant", help="Let named agents decide each other's non-high-risk approvals")
    rev_grant.add_argument("thread_id")
    rev_grant.add_argument("--approvers", required=True, help="Comma-separated agent/token names (or *)")
    rev_grant.add_argument("--minutes", type=int, default=120)
    rev_grant.add_argument("--max-decisions", type=int, default=20)
    rev_grant.set_defaults(func=_cmd_review)
    for action in ("revoke", "show"):
        sp = rev_sub.add_parser(action, help=f"{action} the grant of a thread")
        sp.add_argument("thread_id")
        sp.set_defaults(func=_cmd_review)

    # label (persistent display overrides)
    p_lab = sub.add_parser("label", help="Set persistent region/color/mono for a node (admin only)")
    p_lab.add_argument("agent", help="Node name")
    p_lab.add_argument("--url", required=True, help="Hub HTTP URL")
    p_lab.add_argument("--admin-token", default="", help="Admin token (or AGENTLOOM_ADMIN_TOKEN)")
    p_lab.add_argument("--region", default=None)
    p_lab.add_argument("--color", default=None)
    p_lab.add_argument("--mono", default=None)
    p_lab.set_defaults(func=_cmd_label)

    # artifact
    p_art = sub.add_parser("artifact", help="Upload, list, or download Hub artifacts")
    p_art.add_argument("--url", default=None, help="Hub HTTP URL (or AGENTLOOM_URL)")
    p_art.add_argument("--token", default="", help="Access token (or AGENTLOOM_TOKEN)")
    p_art.add_argument("--token-file", default="", help="Path to file containing token")
    art_sub = p_art.add_subparsers(dest="artifact_action", required=True)

    art_up = art_sub.add_parser("upload", help="Upload a local file as a Hub artifact")
    art_up.add_argument("file_path", help="Local file path to upload")
    art_up.add_argument("--thread-id", default="", help="Optional thread ID")
    art_up.add_argument("--filename", default="", help="Override artifact filename")
    art_up.set_defaults(func=_cmd_artifact)

    art_ls = art_sub.add_parser("list", help="List artifacts (optionally by thread)")
    art_ls.add_argument("--thread-id", default="", help="Optional thread ID")
    art_ls.set_defaults(func=_cmd_artifact)

    art_dl = art_sub.add_parser("download", help="Download an artifact by ID")
    art_dl.add_argument("artifact_id", help="Artifact ID")
    art_dl.add_argument("--output", "-o", default="", help="Destination file path")
    art_dl.set_defaults(func=_cmd_artifact)

    # memory
    p_mem = sub.add_parser("memory", help="List, add or delete shared long-term memories")
    p_mem.add_argument("--url", default=None, help="Hub HTTP URL (or AGENTLOOM_URL)")
    p_mem.add_argument("--token", default="", help="Operator token (or AGENTLOOM_TOKEN)")
    p_mem.add_argument("--token-file", default="", help="Path to file containing token")
    mem_sub = p_mem.add_subparsers(dest="memory_action", required=True)

    def _conn_opts(sp: argparse.ArgumentParser) -> None:
        # also accept the connection options after the action (`memory list --token X`)
        sp.add_argument("--url", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        sp.add_argument("--token", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        sp.add_argument("--token-file", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    mem_ls = mem_sub.add_parser("list", help="List/search memories")
    mem_ls.add_argument("--query", "-q", default="", help="Full-text query")
    mem_ls.add_argument("--scope", default="", help="Comma-separated scopes (global, project:x, agent:y)")
    mem_ls.add_argument("--all", action="store_true", help="Include superseded (merged) memories")
    _conn_opts(mem_ls)
    mem_ls.set_defaults(func=_cmd_memory)
    mem_add = mem_sub.add_parser("add", help="Add a memory")
    mem_add.add_argument("content", help="Memory text")
    mem_add.add_argument("--title", default="", help="Short title")
    mem_add.add_argument("--scope", default="global", help="global | project:<name> | agent:<name>")
    _conn_opts(mem_add)
    mem_add.set_defaults(func=_cmd_memory)
    mem_dd = mem_sub.add_parser("dedupe", help="Find near-duplicate memories (admin); --apply marks them superseded")
    mem_dd.add_argument("--apply", action="store_true", help="Apply (default is a dry run)")
    mem_dd.add_argument("--threshold", type=float, default=0.6, help="Similarity threshold 0.3-1.0")
    _conn_opts(mem_dd)
    mem_dd.set_defaults(func=_cmd_memory)
    mem_rm = mem_sub.add_parser("delete", help="Delete a memory by id")
    mem_rm.add_argument("memory_id")
    _conn_opts(mem_rm)
    mem_rm.set_defaults(func=_cmd_memory)

    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
