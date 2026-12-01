"""Worker-side tool-use policy for agent CLIs (hard deny + always-ask guard rails).

The policy is evaluated for *every* tool call through a PreToolUse hook, so it
applies in every permission mode, including AgentLoom's "allow everything" mode.
It is a guard rail against accidents and prompt injection, not a sandbox:

* ``deny``  – never runs (credential files, the residential-egress wrapper, ...).
* ``ask``   – always needs an explicit human decision, even in "allow everything"
              mode (egress/proxy config, service restarts, destructive commands).
* ``allow`` – falls through to the normal permission flow.

Operators can extend or replace the defaults with ``--policy-file policy.json``::

    {
      "extend": true,
      "deny_paths": ["~/private"],
      "protected_write": ["/etc/hosts"],
      "ask_paths": ["/srv/prod"],
      "ask_commands": ["\\bkubectl\\s+delete\\b"],
      "deny_commands": []
    }
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from agentloom import pathutil

# Files whose *contents* must never be read or exfiltrated by an agent.
DEFAULT_DENY_PATHS: list[str] = [
    "~/.secrets",
    "~/.ssh/id_*",
    "~/.ssh/*_key",
    "~/.claude/.credentials.json",
    "**/.credentials.json",
    "~/.agentloom-worker/**/*.token",
    "/etc/shadow",
    "/etc/gshadow",
]

# Files that may be read but must never be modified by an agent (egress guard).
DEFAULT_PROTECTED_WRITE: list[str] = [
    "/usr/local/bin/claude",
    "/opt/node/bin/claude",
]

# Modifying anything under these paths always needs a human decision.
DEFAULT_ASK_PATHS: list[str] = [
    "/usr/local/etc/xray",
    "/etc/xray",
    "/etc/haproxy",
    "/etc/caddy",
    "/etc/hysteria",
    "/etc/systemd/system",
    "/etc/sysctl.d",
    "/etc/ssh",
    "/etc/nftables.conf",
    "/etc/iptables",
]

DEFAULT_ASK_COMMANDS: list[str] = [
    r"\bsystemctl\s+(?:--\S+\s+)*(?:stop|restart|disable|mask|kill)\s+\S*(?:xray|haproxy|caddy|ssh|hysteria|agent-chat|agentloom)",
    r"\b(?:reboot|shutdown|poweroff|halt)\b",
    r"\biptables\s+(?:-t\s+\S+\s+)?-(?:F|X|P)\b",
    r"\bnft\s+flush\b",
    r"\bufw\s+(?:disable|reset)\b",
    r"\bgit\s+push\b[^\n;&|]*(?:--force\b|\s-f\b)",
    r"\bmkfs(?:\.\w+)?\b",
    r"\bdd\b[^\n;&|]*\bof=/dev/",
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z)?sh\b",
    r"\brm\s+(?:-\w+\s+)*-\w*r\w*\s+(?:-\w+\s+)*(?:/|/\*|~|~/|/root|/etc|/usr|/var|/opt|/home|/boot)(?:\s|$|;|&)",
]

DEFAULT_DENY_COMMANDS: list[str] = [
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"\brm\s+(?:-\w+\s+)*-\w*r\w*\s+(?:-\w+\s+)*(?:--no-preserve-root\s+)?/(?:\*)?(?:\s|$|;|&)",
    r"--no-preserve-root",
]

FILE_TOOLS_READ = {"Read", "Glob", "Grep", "LS", "NotebookRead"}
FILE_TOOLS_WRITE = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell", "BashOutput"}
_WRITE_VERBS = re.compile(
    r"(?:\btee\b|\bcp\b|\bmv\b|\brsync\b|\bsed\s+(?:-\w+\s+)*-\w*i|\brm\b|\bchmod\b|\bchown\b|\bln\b|"
    r"\binstall\b|\btruncate\b|\bdd\b|\bnano\b|\bvim?\b|\bpatch\b|\bperl\s+(?:-\w+\s+)*-\w*i|\bunlink\b|\bshred\b)"
)


@dataclass
class PolicyDecision:
    action: str  # "allow" | "ask" | "deny"
    reason: str = ""

    @property
    def is_allow(self) -> bool:
        return self.action == "allow"


def _home() -> str:
    return os.path.expanduser("~")


def _expand(pattern: str) -> str:
    return os.path.expanduser(pattern.strip())


def _has_glob(p: str) -> bool:
    return any(ch in p for ch in "*?[")


def _path_matches(path: str, pattern: str) -> bool:
    """Match an absolute path against a file/dir/glob pattern (dir patterns match descendants).

    On Windows both sides are compared as lower-case '/'-separated strings, so a home-relative
    pattern (expanded to ``C:\\Users\\x/.config/...``) still matches ``C:\\Users\\X\\.config\\...``.
    """
    pat = pathutil.match_form(_expand(pattern))
    path = pathutil.match_form(path)
    if pat.startswith("**/"):
        tail = pat[3:]
        return fnmatch.fnmatch(os.path.basename(path), tail) or fnmatch.fnmatch(path, "*/" + tail)
    if _has_glob(pat):
        if fnmatch.fnmatch(path, pat):
            return True
        # glob directory pattern: anything below a matching directory
        parts = path.split("/")
        for i in range(1, len(parts)):
            if fnmatch.fnmatch("/".join(parts[:i]), pat):
                return True
        return False
    pat = pat.rstrip("/") or "/"
    return path == pat or path.startswith(pat + "/")


def _pattern_forms(pattern: str) -> list[str]:
    """Regex fragments for every way a path pattern may be spelled inside a shell command."""
    raw = pattern.strip()
    if raw.startswith("**/"):
        tail = raw[3:]
        return [re.escape(tail).replace(r"\*", r"[^\s'\"/]*")]
    home = _home()
    forms: set[str] = set()
    if raw.startswith("~"):
        rest = raw[1:]
        forms.update({"~" + rest, "$HOME" + rest, "${HOME}" + rest, home + rest})
    elif home and home != "/" and raw.startswith(home + "/"):
        rest = raw[len(home):]
        forms.update({raw, "~" + rest, "$HOME" + rest, "${HOME}" + rest})
    else:
        forms.add(raw)
    if pathutil.IS_WINDOWS:
        for form in list(forms):
            if form.startswith("~"):
                forms.update({"%USERPROFILE%" + form[1:], "$env:USERPROFILE" + form[1:]})
        forms.update({f.replace("/", "\\") for f in list(forms)})
    return [
        re.escape(form).replace(r"\*\*", r"[^\s'\"]*").replace(r"\*", r"[^\s'\"/]*").replace(r"\?", ".")
        for form in sorted(forms)
    ]


# Windows: paths are case-insensitive and may end at a backslash.
_RX_FLAGS = re.IGNORECASE if pathutil.IS_WINDOWS else 0
_PATH_END = r"(?:[/\\\s'\";|&)]|$)" if pathutil.IS_WINDOWS else r"(?:[/\s'\";|&)]|$)"


def _pattern_regexes(pattern: str) -> list[re.Pattern]:
    """Regexes that find a path pattern mentioned anywhere inside a shell command."""
    return [re.compile(f + _PATH_END, _RX_FLAGS) for f in _pattern_forms(pattern)]


def _redirect_regexes(pattern: str) -> list[re.Pattern]:
    """Regexes that find a shell redirection *into* a path pattern (``> path`` / ``>> path``)."""
    return [re.compile(r">>?\|?\s*['\"]?" + f + _PATH_END, _RX_FLAGS) for f in _pattern_forms(pattern)]


@dataclass
class ToolPolicy:
    deny_paths: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_PATHS))
    protected_write: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED_WRITE))
    ask_paths: list[str] = field(default_factory=lambda: list(DEFAULT_ASK_PATHS))
    ask_commands: list[str] = field(default_factory=lambda: list(DEFAULT_ASK_COMMANDS))
    deny_commands: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_COMMANDS))

    def __post_init__(self) -> None:
        self._compile()

    def _compile(self) -> None:
        self._deny_cmd = [re.compile(p, re.IGNORECASE) for p in self.deny_commands]
        self._ask_cmd = [re.compile(p, re.IGNORECASE) for p in self.ask_commands]
        self._deny_path_rx = [(p, rx) for p in self.deny_paths for rx in _pattern_regexes(p)]
        self._protected_rx = [(p, rx) for p in self.protected_write for rx in _pattern_regexes(p)]
        self._protected_redirect_rx = [(p, rx) for p in self.protected_write for rx in _redirect_regexes(p)]
        self._ask_path_rx = [(p, rx) for p in self.ask_paths for rx in _pattern_regexes(p)]
        self._ask_redirect_rx = [(p, rx) for p in self.ask_paths for rx in _redirect_regexes(p)]

    @classmethod
    def load(cls, path: Optional[str]) -> "ToolPolicy":
        if not path:
            return cls()
        with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
            data = json.load(f)
        extend = bool(data.get("extend", True))
        base = cls() if extend else cls(deny_paths=[], protected_write=[], ask_paths=[], ask_commands=[], deny_commands=[])
        for key in ("deny_paths", "protected_write", "ask_paths", "ask_commands", "deny_commands"):
            extra = data.get(key) or []
            if isinstance(extra, list):
                getattr(base, key).extend(str(x) for x in extra if str(x).strip())
        base._compile()
        return base

    # ── evaluation ────────────────────────────────────────────────────
    def _resolve(self, raw: str, cwd: str) -> str:
        p = os.path.expanduser(str(raw or "").strip())
        if not os.path.isabs(p):
            p = os.path.join(cwd or os.getcwd(), p)
        try:
            return os.path.realpath(p)
        except OSError:
            return os.path.abspath(p)

    def _first_match(self, path: str, patterns: Iterable[str]) -> Optional[str]:
        for pat in patterns:
            if _path_matches(path, pat):
                return pat
        return None

    def check_path(self, raw_path: str, cwd: str, write: bool) -> PolicyDecision:
        if not raw_path:
            return PolicyDecision("allow")
        candidates = {self._resolve(raw_path, cwd)}
        lexical = os.path.abspath(os.path.join(cwd or os.getcwd(), os.path.expanduser(str(raw_path))))
        candidates.add(lexical)
        for path in candidates:
            hit = self._first_match(path, self.deny_paths)
            if hit:
                return PolicyDecision("deny", f"受保护的凭证路径（{hit}），AgentLoom 策略禁止访问")
            if write:
                hit = self._first_match(path, self.protected_write)
                if hit:
                    return PolicyDecision("deny", f"受保护文件（{hit}）只读，AgentLoom 策略禁止修改")
                hit = self._first_match(path, self.ask_paths)
                if hit:
                    return PolicyDecision("ask", f"修改敏感配置路径（{hit}）需要人工确认")
        return PolicyDecision("allow")

    def check_command(self, command: str) -> PolicyDecision:
        cmd = command or ""
        for rx in self._deny_cmd:
            if rx.search(cmd):
                return PolicyDecision("deny", "命令命中 AgentLoom 禁止规则（破坏性操作）")
        for pat, rx in self._deny_path_rx:
            if rx.search(cmd):
                return PolicyDecision("deny", f"命令涉及受保护的凭证路径（{pat}），AgentLoom 策略禁止")
        writes = bool(_WRITE_VERBS.search(cmd))
        for pat, rx in self._protected_redirect_rx:
            if rx.search(cmd):
                return PolicyDecision("deny", f"命令会写入受保护文件（{pat}），AgentLoom 策略禁止")
        if writes:
            for pat, rx in self._protected_rx:
                if rx.search(cmd):
                    return PolicyDecision("deny", f"命令可能修改受保护文件（{pat}），AgentLoom 策略禁止")
        for pat, rx in self._ask_redirect_rx:
            if rx.search(cmd):
                return PolicyDecision("ask", f"命令会写入敏感配置（{pat}），需要人工确认")
        if writes:
            for pat, rx in self._ask_path_rx:
                if rx.search(cmd):
                    return PolicyDecision("ask", f"命令可能修改敏感配置（{pat}），需要人工确认")
        for rx in self._ask_cmd:
            if rx.search(cmd):
                return PolicyDecision("ask", "高风险命令（服务启停/重启主机/破坏性操作/强推等），需要人工确认")
        return PolicyDecision("allow")

    def evaluate(self, tool_name: str, tool_input: dict, cwd: str = "") -> PolicyDecision:
        """Evaluate one tool call. Unknown tools fall through to the normal permission flow."""
        name = (tool_name or "").strip()
        data = tool_input if isinstance(tool_input, dict) else {}
        if name in SHELL_TOOLS:
            return self.check_command(str(data.get("command") or ""))
        if name in FILE_TOOLS_READ or name in FILE_TOOLS_WRITE:
            write = name in FILE_TOOLS_WRITE
            worst = PolicyDecision("allow")
            for key in ("file_path", "notebook_path", "path"):
                if data.get(key):
                    d = self.check_path(str(data[key]), cwd, write=write)
                    if d.action == "deny":
                        return d
                    if d.action == "ask":
                        worst = d
            pattern = str(data.get("pattern") or "")
            if name in ("Glob", "Grep") and pattern:
                for pat, rx in self._deny_path_rx:
                    if rx.search(pattern):
                        return PolicyDecision("deny", f"搜索模式涉及受保护的凭证路径（{pat}）")
            return worst
        return PolicyDecision("allow")


__all__ = ["ToolPolicy", "PolicyDecision"]
