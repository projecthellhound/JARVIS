# core/interruptions.py
"""
Spoken interruptions while J.A.R.V.I.S. is replying.

Pure text logic, no audio or UI: the desktop app decides *when* to ask (during
playback, or right after a reply), this module decides *what* the operator meant.

    classify("stop")                          -> STOP
    classify("skip this")                     -> SKIP
    classify("wait, just the afternoon")      -> REVISE  ("just the afternoon")
    classify("what time does the bus stop?")  -> NONE    (an ordinary request)

A command must be the whole utterance (after wake words, fillers and
punctuation are removed). That is what keeps "the bus stop" or "stop the
music" from silencing the reply: only an utterance that is nothing but a stop
command is one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

STOP = "stop"
SKIP = "skip"
REVISE = "revise"
NONE = "none"

_WAKE = r"(?:hey\s+|ok(?:ay)?\s+|yo\s+|hi\s+|alright\s+)?(?:jarvis|jarvik|jarbis|jarv)"
_LEAD_FILLER = r"(?:please|ok(?:ay)?|alright|all\s+right|oh|um+|uh+|er+|hmm+|so|hey|sir)"
_TAIL_FILLER = r"(?:please|now|thanks|thank\s+you|jarvis|mate|sir|already|for\s+a\s+(?:sec|second|moment))"

_STOP_CORE = (
    r"stop(?:\s+(?:it|that|there|talking|speaking|now|reading))?"
    r"|(?:that'?s|that\s+is)\s+enough|enough(?:\s+(?:now|already))?"
    r"|shut\s+up|be\s+quiet|quiet|hush|silence|shh+|sh"
    r"|(?:ok(?:ay)?\s+)?(?:i\s+)?got\s+it(?:\s+thanks)?"
)
_SKIP_CORE = (
    r"skip(?:\s+(?:this|that|it|ahead))?(?:\s+one)?"
    r"|next(?:\s+one)?|(?:go\s+to\s+the\s+)?next\s+(?:item|one|event)"
    r"|move\s+on|skip\s+to\s+the\s+next(?:\s+(?:one|item|event))?"
)

_STOP_RE = re.compile(rf"^(?:{_STOP_CORE})$")
_SKIP_RE = re.compile(rf"^(?:{_SKIP_CORE})$")

# Correction openers: what people say when they change their mind mid-answer.
_REVISE_MARKER_RE = re.compile(
    r"^(?:wait|hold\s+on|hang\s+on|actually|sorry|no|nope|scratch\s+that|i\s+mean|make\s+(?:it|that)|"
    r"change\s+(?:it|that)\s+to|instead)\b[\s,.:;!-]*(?P<rest>.*)$"
)
# Narrowing phrases that are a correction on their own *while a reply is playing*
# ("just the afternoon", "only tomorrow"), but would be odd as a fresh request.
_NARROW_RE = re.compile(r"^(?:just|only|except|not)\b")


@dataclass(frozen=True)
class Interruption:
    kind: str                # STOP | SKIP | REVISE | NONE
    text: str = ""           # for REVISE: the correction itself ("just the afternoon")


def normalize(text: str) -> str:
    """Lower-case words only: wake words and fillers removed from both ends."""
    t = (text or "").lower()
    t = t.replace("\u2019", "'")
    t = re.sub(r"[^\w\s']", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(3):
        t2 = re.sub(rf"^(?:{_WAKE}|{_LEAD_FILLER})\b\s*", "", t).strip()
        t2 = re.sub(rf"(?:^|\s+)(?:{_WAKE}|{_TAIL_FILLER})$", "", t2).strip()
        if t2 == t:
            break
        t = t2
    return t


def classify(text: str, *, reply_active: bool = True) -> Interruption:
    """What an utterance means as an interruption.

    reply_active: J.A.R.V.I.S. is speaking, or has only just finished. Narrowing
    phrases ("only tomorrow") count as corrections only then.
    """
    norm = normalize(text)
    if not norm:
        return Interruption(NONE)
    if _STOP_RE.match(norm):
        return Interruption(STOP)
    if _SKIP_RE.match(norm):
        return Interruption(SKIP)

    m = _REVISE_MARKER_RE.match(norm)
    if m:
        rest = m.group("rest").strip()
        # "wait" / "actually" alone is a pause, not a new request: treat as stop.
        if not rest:
            return Interruption(STOP)
        if _STOP_RE.match(rest):
            return Interruption(STOP)
        if _SKIP_RE.match(rest):
            return Interruption(SKIP)
        # "no, what's the weather in Paris" is a new request with a polite opener, not a
        # correction of the last one. A correction is short, or narrows the last request.
        n = len(rest.split())
        if reply_active and (n <= 6 or (n <= 10 and (_NARROW_RE.match(rest) or _mentions_qualifier(rest)))):
            return Interruption(REVISE, _original_case_tail(text, rest))
        return Interruption(NONE)

    if reply_active and _NARROW_RE.match(norm) and len(norm.split()) <= 6:
        return Interruption(REVISE, _original_case_tail(text, norm))
    return Interruption(NONE)


def _original_case_tail(original: str, norm_rest: str) -> str:
    """The correction as the operator said it (keeps capitals), minus the opener."""
    words = norm_rest.split()
    if not words:
        return norm_rest
    m = re.search(re.escape(words[0]), original or "", re.I)
    tail = (original[m.start():] if m else norm_rest).strip()
    return re.sub(r"[\s.!?]+$", "", tail)


# ── Merging a correction into the request it corrects ───────────────────
_DAY = (r"today|tonight|tomorrow(?:\s+(?:morning|afternoon|evening|night))?|yesterday|this\s+week|next\s+week|"
        r"this\s+weekend|next\s+weekend|(?:on\s+|next\s+|this\s+)?(?:monday|tuesday|wednesday|thursday|friday|"
        r"saturday|sunday)")
_PART = r"morning|afternoon|evening|night|lunch(?:time)?"
_DAY_RE = re.compile(rf"\b(?:{_DAY})\b", re.I)
_PART_RE = re.compile(rf"\b(?:(?:this|the|in\s+the|for\s+the)\s+)?(?:{_PART})\b", re.I)


def _mentions_qualifier(text: str) -> bool:
    return bool(_DAY_RE.search(text) or _PART_RE.search(text))


def _part_of_day(text: str) -> Optional[str]:
    m = re.search(rf"\b({_PART})\b", text, re.I)
    if not m:
        return None
    word = m.group(1).lower()
    return "lunchtime" if word.startswith("lunch") else word


def merge_revision(original: str, correction: str) -> str:
    """The request the operator means now: the original topic with the correction applied.

    "What's on my calendar today?" + "just the afternoon" -> "What's on my calendar this afternoon?"
    "What's on my calendar today?" + "only tomorrow"      -> "What's on my calendar tomorrow?"
    Anything that is not a time/date change is appended as an explicit correction, so the
    answering model still sees the original topic.
    """
    orig = (original or "").strip()
    corr = re.sub(r"^(?:just|only)\s+", "", (correction or "").strip(), flags=re.I).strip()
    if not orig:
        return correction.strip()
    if not corr:
        return orig
    q = "?" if orig.rstrip().endswith("?") else ""
    base = orig.rstrip(" ?.!")

    day_m = _DAY_RE.search(corr)
    part = _part_of_day(corr)
    if day_m or part:
        new_day = day_m.group(0) if day_m else None
        if new_day:
            new_day = re.sub(r"^(?:on|this|next)\s+", lambda m: m.group(0).lower(), new_day, flags=re.I)
            if re.fullmatch(r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)", new_day, re.I):
                new_day = "on " + new_day.capitalize()
            elif not re.search(r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)", new_day, re.I):
                new_day = new_day.lower()
        if new_day and re.search(rf"\b(?:{_PART})\b", new_day):
            part = None  # "tomorrow afternoon" already carries the part of day
        if new_day:
            if _DAY_RE.search(base):
                base = _DAY_RE.sub(new_day, base, count=1)
            else:
                base = f"{base} {new_day}"
        if part:
            phrase = f"at {part}" if part == "lunchtime" else f"in the {part}"
            if _PART_RE.search(base):
                base = _PART_RE.sub(phrase, base, count=1)
            elif re.search(r"\btoday\b", base, re.I):
                base = re.sub(r"\btoday\b", f"this {part}" if part != "lunchtime" else "at lunchtime", base,
                              count=1, flags=re.I)
            else:
                base = f"{base} {phrase}"
        return re.sub(r"\s+", " ", base).strip() + q
    return f"{base}{q} (Correction: {correction.strip()})"


# ── Structured replies: one spoken item at a time ───────────────────────
_LIST_HEAD_RE = re.compile(r"^(?P<head>.*?\b\d+\s+[a-z][\w ]*?(?:\s+\w+)*?:)\s*(?P<body>.+)$", re.I | re.S)


def split_items(text: str) -> List[str]:
    """Split a list-shaped reply into spoken items: a lead-in, then one entry per item.

    "Right, Sir. 3 events today: 9:00 AM Standup; 11:00 AM Review; 2:00 PM 1:1."
        -> ["Right, Sir. 3 events today:", "9:00 AM Standup.", "11:00 AM Review.", "2:00 PM 1:1."]
    Also handles newline / bullet lists. Returns [text] when it is not a list.
    """
    t = (text or "").strip()
    if not t:
        return []
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    bullets = [re.sub(r"^(?:[-*\u2022]|\d+[.)])\s+", "", ln) for ln in lines]
    if len(lines) >= 3 and sum(1 for ln in lines if re.match(r"^(?:[-*\u2022]|\d+[.)])\s+", ln)) >= 2:
        head = [] if re.match(r"^(?:[-*\u2022]|\d+[.)])\s+", lines[0]) else [lines[0]]
        items = bullets[len(head):]
        return head + [_end(i) for i in items if i]
    m = _LIST_HEAD_RE.match(t)
    if m and m.group("body").count(";") >= 1:
        head = m.group("head").strip()
        body = m.group("body").strip()
        tail = ""
        more = re.search(r"\s+and\s+(\d+)\s+more\.?$", body, re.I)
        if more:
            tail = f"And {more.group(1)} more."
            body = body[:more.start()]
        parts = [p.strip() for p in body.split(";") if p.strip()]
        if len(parts) >= 2:
            out = [head] + [_end(p) for p in parts]
            if tail:
                out.append(tail)
            return out
    return [t]


def _end(s: str) -> str:
    s = s.strip()
    return s if re.search(r"[.!?]$", s) else s + "."


# ── Echo of our own voice ───────────────────────────────────────────────
def is_recent_echo(heard: str, recently_spoken: Sequence[str]) -> bool:
    """A short utterance whose words J.A.R.V.I.S. just said, in the same order, is the
    speakers leaking into the microphone, not the operator. Used for one- and two-word
    phrases that the general echo check ignores ("stop" inside "the bus stop is close")."""
    words = normalize(heard).split()
    if not words:
        return False
    needle = " " + " ".join(words) + " "
    for said in recently_spoken:
        hay = " " + " ".join(normalize(said).split()) + " "
        if needle in hay:
            return True
    return False


def _tokens(text: str) -> List[str]:
    # "11.30am" and "11:30 AM" both give ["11", "30", "am"]
    return re.findall(r"[a-z]+|\d+", (text or "").lower().replace("'", ""))


def _contains_run(hay: List[str], run: List[str]) -> bool:
    n = len(run)
    return any(hay[i:i + n] == run for i in range(len(hay) - n + 1))


def strip_echo(heard: str, recently_spoken: Sequence[str]) -> str:
    """Remove J.A.R.V.I.S.'s own words from the start and end of a transcript captured while
    he was talking ("11.30am. Wait, just the afternoon." -> "Wait, just the afternoon.").

    Only a run of two or more tokens that he said in that order is removed, so a single
    shared word ("the", "afternoon") never eats the operator's words. Returns "" when the
    whole transcript was his voice, and the transcript unchanged when nothing matched."""
    words = (heard or "").split()
    if not words:
        return ""
    spoken = [_tokens(s) for s in recently_spoken if s]
    vocab = {t for toks in spoken for t in toks}
    if not vocab:
        return heard.strip()
    # A capture often spans two of his phrases: also match across phrase boundaries.
    spoken.append([t for toks in spoken for t in toks])

    def echo_word(w: str) -> bool:
        toks = _tokens(w)
        return bool(toks) and all(t in vocab for t in toks)

    def run_ok(ws: List[str]) -> bool:
        toks = [t for w in ws for t in _tokens(w)]
        return len(toks) >= 2 and any(_contains_run(sp, toks) for sp in spoken)

    lo, hi = 0, len(words)
    while True:  # peel his phrases off both ends until what is left isn't his
        a = lo
        while a < hi and echo_word(words[a]):
            a += 1
        while a > lo and not run_ok(words[lo:a]):
            a -= 1  # keep only a run he said in that order
        b = hi
        while b > a and echo_word(words[b - 1]):
            b -= 1
        while b < hi and not run_ok(words[b:hi]):
            b += 1
        if a == lo and b == hi:
            break
        lo, hi = a, b
    if lo == 0 and hi == len(words):
        return heard.strip()
    if lo >= hi:
        return ""
    return " ".join(words[lo:hi]).strip(" ,.;:-")


def split_phrases(text: str, max_len: int = 240) -> List[str]:
    """Sentence-sized phrases for speech (long sentences split at natural punctuation)."""
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if not t:
        return []
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'\u201c])", t)
    out: List[str] = []
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(s) > max_len:
            out.extend(p.strip() for p in re.split(r"(?<=[,;:])\s+", s) if p.strip())
        else:
            out.append(s)
    return out


def spoken_fraction_ok(received_s: float, phrase: str, chars_per_s: float = 16.0) -> bool:
    """Was enough of a phrase heard before the voice failed to count it as said?

    Used to resume from the next unspoken phrase without repeating one the operator
    mostly heard. Fish Audio speaks roughly 14-20 characters a second."""
    expected = max(0.6, len(phrase or "") / max(chars_per_s, 1.0))
    return received_s >= 0.6 * expected
