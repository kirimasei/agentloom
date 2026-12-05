"""Shared pieces for adapters that keep a long-lived agent session per thread (Claude Code, Codex)."""

from __future__ import annotations

from agentloom.protocol import format_memories, format_pending_approvals
from agentloom.worker.adapters import RunContext

HISTORY_CHAR_BUDGET = 30000
MEMORY_CHAR_BUDGET = 8000

AUX_PROMPTS = {
    "title": (
        "用不超过16个汉字概括下面这段对话的主题，作为对话列表里的标题。"
        "只输出标题本身，不要引号、标点、前缀或解释。\n\n{text}"
    ),
    "summary": (
        "用中文写一段不超过300字的摘要，记录这段对话的目标、关键决定、结论和未完成事项，供以后的会话参考。"
        "只输出摘要正文。\n\n{text}"
    ),
}


def aux_prompt(task: str, text: str) -> str:
    template = AUX_PROMPTS.get(task)
    if not template:
        raise ValueError(f"unknown aux task: {task}")
    return template.format(text=text[:8000])


def agentloom_instructions(name: str, extra_system_prompt: str = "", thread_extra: str = "") -> str:
    """Standing instructions telling a session agent how AgentLoom threads, files and memory work."""
    lines = [
        f"You are running inside AgentLoom as worker node '{name}', collaborating with humans and other AI agents in shared threads.",
        "Each user turn shows who sent the message ([来自 X 的消息]) and may include new thread messages, shared memories and attached files.",
        "Your final answer of each turn is posted to the thread verbatim; your tool calls are shown live to the humans as cards.",
        "Files: attachments sent to you are already downloaded and their local paths are listed. To send files back, write them to disk and put `[[ARTIFACT_UPLOAD: /absolute/path]]` (optionally `| name.ext`) on its own line in your final answer; directories are zipped automatically. Never upload credentials.",
        f"Hand-off: to ask another agent for help, @mention it in your final answer (never mention yourself, @{name}).",
        "Long-term shared memory (BE STRICT — default is NOT to save): only save a memory when the user explicitly asks you to remember something, or when a durable cross-session rule/preference/architecture decision is established. NEVER save one-off troubleshooting results, temporary status updates (e.g. 'tool restored', 'project cleaned'), or single-task progress.",
        "When updating an existing topic, reuse its exact title or add `| supersedes=<mem_id>` instead of creating a duplicate:",
        "[[MEMORY: scope | short title]]",
        "the durable fact, decision or preference",
        "[[/MEMORY]]",
        f"scope is global, project:<name> or agent:{name}. To archive an outdated injected memory, put `[[MEMORY_FORGET: <mem_id> | brief reason]]` on its own line.",
        "Some paths (credential files, the residential egress wrapper) are blocked by AgentLoom policy; do not try to work around a block — explain it instead.",
    ]
    if extra_system_prompt:
        lines.append(extra_system_prompt)
    if thread_extra:
        lines.append("Additional instructions for this thread:\n" + thread_extra)
    return "\n".join(lines)


def build_turn_content(ctx: RunContext, state: dict, node_name: str, fresh: bool) -> str:
    """The text sent to a session for one AgentLoom message.

    A fresh session gets the earlier thread history; a continuing one only what was said since this node's
    last reply. Memories are injected once per (id, updated_at); ``state["memory_seen"]`` tracks that.
    """
    recent = list((ctx.raw_msg or {}).get("recent_messages") or [])
    if recent and (recent[-1].get("content") == ctx.content):
        recent = recent[:-1]
    if not fresh and node_name:
        last_mine = max((i for i, m in enumerate(recent) if m.get("sender") == node_name), default=-1)
        recent = recent[last_mine + 1 :]
    parts: list[str] = []
    if recent:
        title = "[此前的线程对话（供参考）]" if fresh else "[自你上次回复后线程里的新消息]"
        lines: list[str] = []
        budget = HISTORY_CHAR_BUDGET
        for m in reversed(recent):
            if m.get("role") == "system" and fresh is False:
                continue
            line = f"[{m.get('sender')}]: {str(m.get('content') or '')[:4000]}"
            if budget - len(line) < 0:
                break
            budget -= len(line)
            lines.append(line)
        if lines:
            parts.append(title + "\n" + "\n\n".join(reversed(lines)))
    if ctx.memories:
        seen = {} if fresh else dict(state.get("memory_seen") or {})
        fresh_items = [m for m in ctx.memories if seen.get(m.get("id")) != m.get("updated_at")]
        block = format_memories(fresh_items[:60])
        if len(block) > MEMORY_CHAR_BUDGET:
            block = block[:MEMORY_CHAR_BUDGET] + "…"
        if block:
            parts.append(block)
        for m in fresh_items:
            seen[m.get("id")] = m.get("updated_at")
        state["memory_seen"] = dict(list(seen.items())[-500:])
    if ctx.attachments:
        parts.append(
            "[已下载的附件]\n"
            + "\n".join(
                f"- {a.get('filename')} ({a.get('size', a.get('size_bytes', 0))} B, id {a.get('id')}) -> {a.get('local_path')}"
                for a in ctx.attachments
            )
        )
    approvals_block = format_pending_approvals((ctx.raw_msg or {}).get("pending_approvals") or [])
    if approvals_block:
        parts.append(approvals_block)
    parts.append(f"[来自 {ctx.sender} 的消息]\n{ctx.content}")
    return "\n\n".join(parts)
