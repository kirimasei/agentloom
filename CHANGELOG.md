# Changelog

## 0.5.1

### Added
- **Hermes adapter model & reasoning effort selection**: auto-discovers configured models and providers via Hermes `GET /api/model/options?include_unconfigured=false` (with lazy retry on gateway startup), routes per-request `model` + `provider` and `model_options.reasoning_effort` over HTTP API (and `-m` / `--reasoning` on CLI fallback), and binds official supported reasoning effort levels per model.
- **Hook-driven external agents (`hook_agents.json`)**: virtual online queue nodes (e.g. `@muse`) with an unauthenticated minimal signal endpoint (`GET /api/hooks/{agent}/{secret}/pending`), authenticated `POST /api/hooks/{agent}/claim` (clears pending immediately to prevent duplicate wakeups), and `POST /api/hooks/{agent}/complete` (posts reply back to the original thread).
- **Inline media previews in chat**: messages referencing image (`png`/`jpg`/`webp`/`gif`), video (`mp4`/`webm`/`mov`), or audio artifact IDs now render inline preview cards / players directly inside chat bubbles with click-to-zoom and download buttons.
- **Memory lifecycle improvements**: `[[MEMORY_FORGET: <id>]]` directive for agents to soft-archive outdated memories, `[mem_id]` tags in injected memory blocks, `POST /api/memories/prune` admin endpoint, stale zero-overlap memory filtering (>30 days), smarter title+content dedupe, and stricter save instructions to prevent noisy per-turn writes.

### Changed
- Console pills, thread settings dialog, and node defaults dialog now render model, effort, permission mode, and cwd controls conditionally based on each adapter's declared `capabilities`, and dynamically update effort options when switching models.

## 0.5.0

### Added
- `--adapter codex`: OpenAI Codex sessions over one long-lived `codex app-server` (JSON-RPC over stdio, built
  against codex-cli 0.173.0). One Codex thread per AgentLoom thread, resumed after worker restarts; model / effort /
  cwd per turn; live text, reasoning summaries, command / file-change (unified diff) / MCP tool cards, plan updates;
  token usage per reply and ChatGPT plan rate limits for the quota bar; interrupt, idle / max-duration limits; a clear
  error when the node is not logged in. Codex runs with the `untrusted` approval policy and every approval it asks for
  goes through AgentLoom's hard policy rules and the thread's permission mode before a human card.
  New flags: `--codex-bin`, `--codex-sandbox`, `--codex-network`, `--codex-home`.
- Thread categories (work / chore / archived), pinning, rule-based then LLM titles (manual titles win), per-thread
  usage totals, auto-archive of idle chores (`AGENTLOOM_ARCHIVE_CHORE_DAYS`, default 7), summary memory on close.
  Titles and summaries run on a node with the `aux` feature: `claude -p` (default `haiku`) or `codex exec`
  (default `gpt-6-luna`); `--aux-model` overrides.
- Layered memory injection (core + relevance within a budget), merge / supersede / pin, dedupe, history.
- Agent cross-review grants per thread, persistent node label overrides, token kinds, `[[APPROVE]]` directives.
- Node defaults (model / effort / permission mode) set by admins; Claude-Code-style selectors in the console.
- Windows worker on v0.4: `files` adapter and `--file-commands` router, `--allow-dir` upload allowlist,
  npm shim unwrapping, `deploy/windows` installer.
- Console: work / chore / archived tabs with pin and context menu, session usage, quota bars, unified-diff
  rendering for Codex file changes.

### Changed
- `--yolo-policy` defaults to `allow`: in yolo mode policy-forced confirmations are auto-approved and recorded in
  the reply's audit trail; hard deny rules always apply.
- `--aux-model` has no global default any more; each adapter picks its own light model.
- Directory uploads stop zipping as soon as the archive passes the artifact size limit (or 50 000 files) and the
  partial zip is removed.

### Fixed
- `--artifact-outbox-dir` is accepted again (deployed win-local launchers pass it).
- Title / summary jobs no longer fail when the worker's default workdir does not exist yet.
- The test suite runs on Windows (fake CLIs via npm-style shims, symlink and line-ending differences).

### Upgrade notes
- The hub database gets four new `threads` columns (`category`, `pinned`, `topic_source`, `usage`); the
  migration only adds columns. Back up `data/` before upgrading anyway.

## 0.4.1

### Added
- Workspace file panel: browse the agent's working directory, view files (line numbers, Markdown,
  images), insert paths into the composer, export files for download, admin-only editing with
  conflict detection. Confined to the thread's workspace roots and the same tool policy the agent obeys
  (credential paths unreadable, protected/sensitive-config paths read-only).

### Fixed
- "Always allow" now remembers only the exact command / file path. Claude Code's prefix-wildcard
  permission suggestions are no longer applied or persisted.

## 0.4.0

### Added
- `--adapter claude`: long-lived Claude Code sessions over the stream-json control protocol
  (resume across restarts, live model/permission switch, interrupt, idle reaping, LRU cap).
- Per-thread agent settings (model, effort, permission mode, cwd, system prompt, project),
  settable from the UI, REST (`PUT /api/threads/{id}/settings`), MCP and the first message.
- Structured run events (`run_event`): text/thinking deltas, tool cards, notices; reply metadata
  (model, duration, cost, usage, tool timeline).
- Three-way tool approvals (allow once / always allow / deny), policy-forced approvals,
  approval cancel/expiry, re-sent approvals after reconnects.
- Worker tool policy (PreToolUse hook): hard-deny credential paths, read-only egress wrapper,
  always-ask for risky commands and config paths; `--policy-file` to extend.
- Chunked resumable uploads (`/api/uploads`), Range-resumable downloads, directory zipping,
  inline previews for safe types, artifact deletion.
- Shared long-term memory (`/api/memories`, FTS search, `[[MEMORY]]` directives, injection into tasks).
- Message search, thread deletion, interrupt / session-reset endpoints, usage relay, `agentloom memory`.
- New web console: live run cards, inline approvals, stop/Esc, default target agent, drag & drop /
  paste uploads with progress, file manager, memory and search dialogs, notifications.

### Changed
- No round cap, no hourly reply cap and no reply truncation by default; agent→agent hop guard instead.
- Hub keeps only a message tail in memory and pages older messages from SQLite.
- UI events are no longer broadcast to workers.
- Operators may decide approvals for nodes inside their ACL.
- Default timeouts: no total cap, 30 min approval wait; artifacts up to 4 GB.
