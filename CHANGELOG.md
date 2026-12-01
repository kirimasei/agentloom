# Changelog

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
