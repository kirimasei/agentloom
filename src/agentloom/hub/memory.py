"""Layered shared memory: similarity, relevance ranking, budgeted injection and dedupe planning.

Tiers (what gets injected into an agent's task):

* **core** (L0) – pinned memories in the visible scopes. Always injected, own small budget.
* **relevant** (L1/L2) – everything else in the visible scopes (``global``, ``agent:<me>``,
  ``project:<p>``, ``thread:<t>`` episodic summaries), ranked by a BM25-style score of the current
  message against the memory (title weighted x2), with small boosts for the current thread/project
  and recency. Only the top items that fit the character budget are injected — no blind truncation.

Pure functions, no dependencies: works for Chinese (character trigrams) and English (words).
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime
from typing import Iterable, Optional

_WORD = re.compile(r"[a-z0-9_][a-z0-9_.\-]{2,}")
_CJK = re.compile(r"[㐀-鿿豈-﫿]+")
_STOP = {"the", "and", "for", "with", "this", "that", "from", "you", "are", "was", "will", "have", "not", "but"}

DEDUPE_THRESHOLD = 0.6
DEFAULT_STALE_DAYS = 30
DEFAULT_PRUNE_AGE_DAYS = 45


def terms(text: str) -> set[str]:
    """Index terms: lower-case ASCII words (>=3 chars) plus CJK character bigrams and trigrams."""
    t = (text or "").lower()
    out = {w for w in _WORD.findall(t) if w not in _STOP}
    for run in _CJK.findall(t):
        if len(run) == 1:
            continue
        for n in (2, 3):
            out.update(run[i : i + n] for i in range(0, max(0, len(run) - n + 1)))
    return out


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of term sets (0..1)."""
    ta, tb = terms(a), terms(b)
    if not ta or not tb:
        return 1.0 if (a or "").strip() == (b or "").strip() and (a or "").strip() else 0.0
    return len(ta & tb) / len(ta | tb)


def memory_text(m: dict) -> str:
    return f"{m.get('title') or ''}\n{m.get('content') or ''}"


def _age_days(iso: str) -> float:
    try:
        return max(0.0, (time.time() - datetime.fromisoformat(iso).timestamp()) / 86400)
    except (TypeError, ValueError):
        return 365.0


def rank(query: str, memories: list[dict], thread_id: str = "", project: str = "") -> list[tuple[float, dict]]:
    """BM25-style relevance of each memory to ``query`` (presence-based tf, idf over the candidates)."""
    q = terms(query)
    n = len(memories) or 1
    docs = [(m, terms(m.get("title") or ""), terms(memory_text(m))) for m in memories]
    df: dict[str, int] = {}
    for _m, _tt, tc in docs:
        for t in tc & q:
            df[t] = df.get(t, 0) + 1
    avg_len = sum(len(tc) for _m, _tt, tc in docs) / n if docs else 1.0
    scored: list[tuple[float, dict]] = []
    for m, tt, tc in docs:
        score = 0.0
        hits = tc & q
        if hits:
            norm = 1.2 * (0.25 + 0.75 * (len(tc) / (avg_len or 1)))
            for t in hits:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                tf = 2.0 if t in tt else 1.0
                score += idf * (tf * 2.2) / (tf + norm)
        scope = m.get("scope") or ""
        if thread_id and scope == f"thread:{thread_id}":
            score = score * 1.5 + 0.5
        elif project and scope == f"project:{project}":
            score *= 1.25
        score += 0.3 / (1.0 + _age_days(m.get("updated_at") or "") / 30)  # mild recency prior
        scored.append((score, m))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


def select_for_injection(
    memories: list[dict],
    query: str,
    thread_id: str = "",
    project: str = "",
    core_budget: int = 1500,
    budget: int = 6000,
    max_items: int = 40,
    item_cap: int = 2000,
    stale_days: int = DEFAULT_STALE_DAYS,
) -> list[dict]:
    """Pick what to inject: all core (pinned) memories within ``core_budget``, then the most relevant
    others within ``budget``. Returns copies with a ``tier`` field ('core' | 'relevant')."""
    out: list[dict] = []
    used = 0
    core = [m for m in memories if m.get("pinned")]
    rest = [m for m in memories if not m.get("pinned")]
    for m in sorted(core, key=lambda x: x.get("updated_at") or "", reverse=True):
        text = (m.get("content") or "")[:item_cap]
        if used + len(text) > core_budget and out:
            break
        out.append({**m, "content": text, "tier": "core"})
        used += len(text)
    left = budget
    q_terms = terms(query)
    has_query = bool(q_terms)
    # Everything fits -> inject all (in relevance order). Only under budget pressure does relevance cut.
    total = sum(min(len(m.get("content") or ""), item_cap) for m in rest)
    selective = total > budget or len(rest) > max(0, max_items - len(out))
    for score, m in rank(query, rest, thread_id, project):
        if len(out) >= max_items or left <= 0:
            break
        is_this_thread = bool(thread_id and m.get("scope") == f"thread:{thread_id}")
        if not is_this_thread and stale_days > 0 and _age_days(m.get("updated_at") or "") > stale_days:
            if has_query and not (terms(memory_text(m)) & q_terms):
                continue  # stale and zero keyword overlap with current turn
        if selective and has_query and score < 0.35 and not is_this_thread:
            continue  # unrelated to this message
        text = (m.get("content") or "")[:item_cap]
        if len(text) > left:
            if left < 300:
                break
            text = text[:left] + "…"
        out.append({**m, "content": text, "tier": "relevant", "score": round(score, 3)})
        left -= len(text)
    return out


def _is_similar_pair(title_a: str, content_a: str, title_b: str, content_b: str, threshold: float) -> bool:
    if title_a and title_a == title_b:
        return True
    s = similarity(f"{title_a}\n{content_a}", f"{title_b}\n{content_b}")
    if s >= threshold:
        return True
    if title_a and title_b and similarity(title_a, title_b) >= 0.55 and similarity(content_a, content_b) >= 0.2:
        return True
    return False


def find_similar(content: str, title: str, candidates: Iterable[dict], threshold: float = DEDUPE_THRESHOLD) -> Optional[dict]:
    """Best existing memory (same scope expected) that the new one should update instead of duplicate."""
    best: tuple[float, Optional[dict]] = (0.0, None)
    new_text = f"{title}\n{content}"
    for m in candidates:
        if m.get("superseded_by"):
            continue
        mt = m.get("title") or ""
        mc = m.get("content") or ""
        if title and mt == title:
            return m
        s = similarity(new_text, memory_text(m))
        if _is_similar_pair(title, content, mt, mc, threshold) and s >= best[0]:
            best = (max(s, 0.01), m)
    return best[1]


def find_stale_memories(memories: Iterable[dict], max_age_days: int = DEFAULT_PRUNE_AGE_DAYS) -> list[dict]:
    """Return unpinned, active memories older than ``max_age_days`` with zero uses."""
    stale: list[dict] = []
    for m in memories:
        if m.get("superseded_by") or m.get("pinned"):
            continue
        if int(m.get("use_count") or 0) > 0:
            continue
        if _age_days(m.get("updated_at") or "") > max_age_days:
            stale.append(m)
    return stale


def plan_dedupe(memories: list[dict], threshold: float = DEDUPE_THRESHOLD) -> list[dict]:
    """Group near-duplicates per scope. Keep the most recently updated (pinned wins); the rest are superseded."""
    by_scope: dict[str, list[dict]] = {}
    for m in memories:
        if not m.get("superseded_by"):
            by_scope.setdefault(m.get("scope") or "global", []).append(m)
    plan: list[dict] = []
    for scope, items in by_scope.items():
        items = sorted(items, key=lambda x: (bool(x.get("pinned")), x.get("updated_at") or ""), reverse=True)
        taken: set[str] = set()
        for i, keep in enumerate(items):
            if keep["id"] in taken:
                continue
            dups = []
            for other in items[i + 1 :]:
                if other["id"] in taken:
                    continue
                if _is_similar_pair(keep.get("title") or "", keep.get("content") or "", other.get("title") or "", other.get("content") or "", threshold):
                    dups.append(other)
                    taken.add(other["id"])
            if dups:
                taken.add(keep["id"])
                plan.append(
                    {
                        "scope": scope,
                        "keep": {"id": keep["id"], "title": keep.get("title"), "updated_at": keep.get("updated_at")},
                        "supersede": [{"id": d["id"], "title": d.get("title"), "updated_at": d.get("updated_at")} for d in dups],
                    }
                )
    return plan
