# core/local_fastpath.py
"""
Questions about this computer that need no language model: answered straight from the
system_ops measurement functions (the same ones the system_ops agent reports with).

This runs before the agents and the chat models, so "What's using my RAM?" gets the real
figures even when every chat provider is down or rate-limited, and never a guessed answer.
"""

from __future__ import annotations

import re
from typing import Callable, Optional, Tuple

_MEM = r"(?:ram|memory)"
_RULES: Tuple[Tuple[str, re.Pattern], ...] = (
    ("memory", re.compile(
        rf"\b(?:what(?:'s|s| is)?|which\s+(?:apps?|programs?|processes?))\s+(?:is\s+|are\s+)?(?:using|eating|hogging|taking(?:\s+up)?)\s+"
        rf"(?:(?:the\s+)?(?:all|most|so\s+much)\s+(?:of\s+)?)?(?:my\s+|the\s+)?{_MEM}\b"
        rf"|\b{_MEM}\s+(?:usage|use|used|left|free|status)\b"
        rf"|\bhow\s+much\s+{_MEM}\b|\bfree\s+{_MEM}\b|\bcheck\s+(?:my\s+|the\s+)?{_MEM}\b"
        rf"|\bam\s+i\s+(?:low\s+on|running\s+out\s+of)\s+{_MEM}\b", re.I)),
    ("processes", re.compile(
        r"\b(?:what(?:'s|s| is)?|which\s+(?:apps?|programs?|processes?))\s+(?:is\s+|are\s+)?(?:using|eating|hogging)\s+"
        r"(?:(?:the\s+)?(?:all|most|so\s+much)\s+(?:of\s+)?)?(?:my\s+|the\s+)?(?:cpu|processor)\b"
        r"|\bcpu\s+(?:usage|load|use)\b|\btop\s+processes\b|\bwhat(?:'s| is)\s+slowing\s+(?:down\s+)?my\s+(?:pc|computer|laptop|machine)\b",
        re.I)),
    ("disk", re.compile(
        r"\b(?:disk|drive|storage)\s+(?:space|usage|left)\b|\bhow\s+much\s+(?:disk|storage|space)\b"
        r"|\bhow\s+full\s+is\s+my\s+(?:disk|drive|hard\s*drive|ssd)\b|\bfree\s+(?:disk\s+)?space\b", re.I)),
    ("uptime", re.compile(
        r"\buptime\b|\bhow\s+long\s+(?:has\s+)?(?:my\s+|the\s+)?(?:system|machine|computer|pc|laptop)\s+been\s+(?:up|on|running)\b",
        re.I)),
)

# Requests that mention the same words but are not questions about this machine's state.
_NOT_LOCAL = re.compile(r"\b(?:buy|price|cost|download\s+more|upgrade|install|what\s+is\s+(?:ram|memory)\b|explain|difference)\b", re.I)


def match(text: str) -> Optional[str]:
    """The kind of local question ("memory", "processes", "disk", "uptime"), or None."""
    t = (text or "").strip()
    if not t or len(t) > 160 or _NOT_LOCAL.search(t):
        return None
    for kind, pattern in _RULES:
        if pattern.search(t):
            return kind
    return None


def _explainer(kind: str) -> Callable[[], str]:
    from core.agents import system_ops_agent as so
    return {"memory": so.explain_memory, "processes": so.explain_processes,
            "disk": so.explain_disk, "uptime": so.explain_uptime}[kind]


def answer(kind: str, salutation: str = "Sir") -> Tuple[bool, str]:
    """(ok, spoken answer). The figures come from the measurement, verbatim; on failure the
    answer says plainly that the reading failed (never an invented number)."""
    try:
        raw = _explainer(kind)()
    except Exception as exc:
        what = {"memory": "memory", "processes": "processor", "disk": "disk", "uptime": "uptime"}[kind]
        return False, f"I couldn't read the {what} figures just now, {salutation} ({type(exc).__name__})."
    text = raw.strip().rstrip(".")
    text = re.sub(r";\s*", ". ", text)
    text = re.sub(r"\bbiggest users:", "The biggest users are", text)
    text = re.sub(r"\bbusiest:", "The busiest are", text)
    text = text[0].upper() + text[1:] if text else text
    return True, f"{text}, {salutation}."
