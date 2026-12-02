"""Thread categories (重要工程 / 日常杂活 / 归档) and title helpers."""

from __future__ import annotations

import re

CATEGORIES = ("work", "chore", "archived")

_MENTIONS = re.compile(r"(?<![\w.-])@[\w][\w-]*")
_CHORE = re.compile(
    r"(部署|上线|发布|测试|跑一下|跑下|重启|启动|停止|检查|查看|看看|看一下|状态|健康|巡检|日志|报错|升级|更新一下|同步|备份|清理|"
    r"磁盘|内存|端口|ping|curl|deploy|release|test|restart|status|health|check|logs?|upgrade|sync|backup|cleanup)",
    re.IGNORECASE,
)
_WORK = re.compile(
    r"(开发|设计|重构|实现|方案|架构|需求|功能|改造|规划|计划|审计|研发|评审|feature|refactor|implement|design|architecture|"
    r"roadmap|milestone|批次)",
    re.IGNORECASE,
)
_POLITE = re.compile(
    r"^(?:(?:你好|您好|嗨|哈喽|hi|hello|hey)[\s,，!！。.~]*)?(?:(?:请你?|麻烦你?|帮我|帮忙|能不能|可以|please|pls)\s*)*",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[。！？!?\n；;]")
_TITLE_JUNK = re.compile(r"^[\s\"'“”‘’「」『』《》【】\[\]()（）#*`>-]+|[\s\"'“”‘’「」『』《》【】\[\]()（）#*`。.!！?？,，:：;；-]+$")


def classify(content: str, sender_role: str = "human") -> str:
    """Rule-based first guess; humans can always re-file a thread."""
    if sender_role in ("agent", "system"):
        return "chore"  # started by a node / automation, not by a person
    text = _MENTIONS.sub(" ", content or "").strip()
    if len(text) > 300 or _WORK.search(text):
        return "work"
    if _CHORE.search(text) and len(text) <= 200:
        return "chore"
    return "work" if len(text) > 60 else "chore"


def rule_title(content: str, limit: int = 24) -> str:
    """Short title from the first message: drop @mentions, greetings and politeness, keep the first sentence."""
    text = _MENTIONS.sub(" ", content or "")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    text = _POLITE.sub("", text, count=1).strip() or text
    first = _SENTENCE_END.split(text, maxsplit=1)[0].strip() or text
    first = _TITLE_JUNK.sub("", first).strip()
    return first[:limit]


def clean_llm_title(raw: str, limit: int = 16) -> str:
    """Normalize a model-written title: first line, no quotes / labels / trailing punctuation, <= ``limit`` chars
    (CJK) or ``2*limit`` chars for mostly-ASCII titles."""
    line = next((ln.strip() for ln in (raw or "").splitlines() if ln.strip()), "")
    line = re.sub(r"^(?:标题|title)\s*[:：]\s*", "", line, flags=re.IGNORECASE)
    line = _TITLE_JUNK.sub("", line).strip()
    if not line:
        return ""
    ascii_ratio = sum(1 for ch in line if ord(ch) < 128) / len(line)
    cap = limit * 2 if ascii_ratio > 0.7 else limit
    return line[:cap].strip()
