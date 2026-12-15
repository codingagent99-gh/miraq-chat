"""
doc_routing/pick.py — Mistral picks what to quote: the passage that answers
the question, and the lines of it that do.

Once a message is routed to the documents (route.py), scores alone are not
enough to choose what to quote. They measure how close the wording is, so a
passage that only points elsewhere can win ("contact us using the contact
details provided below" beats the Contact section that holds them), and they
can't tell a question about one item of a list from a question about the
whole list.

So the top 3 passages go to Mistral, each as numbered lines — the pieces
the index searches (policy_search/match.py split_pieces): prose paragraphs,
single lines of a list or table, sentences of a very long paragraph. That
works the same for any document format. Mistral answers with one of:

  {"passage": n, "from": a, "to": b}   quote lines a..b of passage n
  {"passage": 0}                       none of them answers it
  {"document": n}                      the question is about passage n's whole
                                       document ("tell me about your privacy
                                       policy"): offer its sections as a menu

The quote itself is always the passage's own words (match.py quote_chunks),
never written by the LLM.

pick() returns a Pick, or None when the LLM is off or fails — the caller then
quotes what the scores chose, as before. A reply that can't be used is logged
with its length and start, so the log says what came back. Like tiebreak.py: no topic lists,
temperature 0, the shopper's message through _sanitize_for_llm, and each
answer remembered per store index so the same question always gets the same
quote. A failed call is never remembered.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import List, NamedTuple, Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

MAX_PASSAGES = 3
_MAX_LINES = 30             # numbered lines shown per passage
_LINE_CHARS = 500           # of each line's text in the prompt: whole pieces (sentence groups are
                            # ~400), so the part that answers is never cut off (15 Dec 2026: a
                            # refund page's contact line sat past char 300 of one long piece)
_TEMPERATURE = 0.0
# The model thinks before it answers, and the thinking counts against
# max_tokens: at the chat's default (LLM_MAX_TOKENS, 500) a long prompt could
# use it all up and leave an empty answer. This call gets its own budget.
_MAX_TOKENS = 1500
_CACHE_MAX = 2000
_cache: "OrderedDict[tuple, Pick]" = OrderedDict()
_cache_lock = threading.Lock()

_SYSTEM = (
    "You help an online store's chat assistant answer a shopper's question by quoting the store's documents. "
    "You get the question and up to 3 passages from those documents; each passage's lines are numbered [1], [2], …\n"
    "Choose the passage that answers the question, and the lines to quote:\n"
    "- The passage must itself contain the information asked for. A passage that only mentions the topic, "
    "or says the information is given somewhere else (for example \"see below\" or \"contact us using the "
    "details provided\"), does not answer it.\n"
    "- Quote only what is needed: from the first to the last line that answers the question. For a question "
    "about one item of a list, that is just that item. For a question about what a list contains, or about the "
    "whole topic of the passage, include the whole list.\n"
    "- If the question is about a whole document in general (for example \"tell me about your privacy policy\") "
    "rather than something specific in it, choose a passage from that document as {\"document\": <number>}.\n"
    'Reply with JSON only: {"passage": <number>, "from": <line>, "to": <line>}, '
    'or {"passage": 0} when none of the passages answers it, '
    'or {"document": <number>} as above.'
)


class Pick(NamedTuple):
    kind: str               # "lines" | "none" | "document"
    passage: int = -1       # index into the matches given
    first: int = -1         # pieces to quote (inclusive); -1: the scores' choice
    last: int = -1


def remembered(key: tuple) -> Optional[Pick]:
    with _cache_lock:
        choice = _cache.get(key)
        if choice is not None:
            _cache.move_to_end(key)
        return choice


def remember(key: tuple, choice: Pick) -> None:
    with _cache_lock:
        _cache[key] = choice
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _LINE_CHARS else text[:_LINE_CHARS].rstrip() + " …"


def _passage(i: int, match) -> str:
    u, pieces = match.unit, match.pieces[:_MAX_LINES]
    lines = [f"Passage {i}: {u.doc_title} — {u.heading}"]
    lines += [f"[{j}] {_clip(p.text)}" for j, p in enumerate(pieces, start=1)]
    if len(match.pieces) > _MAX_LINES:
        lines.append(f"(… {len(match.pieces) - _MAX_LINES} more lines)")
    return "\n".join(lines)


def _int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse(content: str, matches: List) -> Optional[Pick]:
    """Mistral's reply as a Pick; None when it doesn't make sense."""
    from llm_fallback import _extract_json_object
    obj = json.loads(_extract_json_object(content or ""))
    if not isinstance(obj, dict):
        return None
    if "document" in obj:
        n = _int(obj.get("document"))
        return Pick("document", n - 1) if n is not None and 1 <= n <= len(matches) else None
    n = _int(obj.get("passage"))
    if n is None:
        return None
    if n == 0:
        return Pick("none")
    if not 1 <= n <= len(matches):
        return None
    count = min(len(matches[n - 1].pieces), _MAX_LINES)
    a, b = _int(obj.get("from")), _int(obj.get("to"))
    if a is None or b is None or not 1 <= a <= b <= count:
        return Pick("lines", n - 1)             # the right passage, its lines from the scores
    return Pick("lines", n - 1, a - 1, b - 1)


def pick(message: str, matches: List) -> Optional[Pick]:
    matches = list(matches)[:MAX_PASSAGES]
    if not matches:
        return None
    try:
        from app_config import LLM_FALLBACK_ENABLED
        if not LLM_FALLBACK_ENABLED:
            return None
        from llm_fallback import LLMClient, _sanitize_for_llm
        user = f"Shopper question: {_sanitize_for_llm(message)}\n\n" + "\n\n".join(
            _passage(i, m) for i, m in enumerate(matches, start=1))
        client = LLMClient()
        client.temperature = _TEMPERATURE
        client.max_tokens = _MAX_TOKENS
        result = client.chat_completion(_SYSTEM, user)
    except Exception as e:
        logger.warning(f"DocRoute: passage pick unavailable ({type(e).__name__}: {e})")
        return None
    content = result.get("content") or ""
    try:
        choice = parse(content, matches)
    except Exception as e:
        choice, why = None, f"{type(e).__name__}: {e}"
    else:
        why = "not a usable answer"
    if choice is None:
        logger.warning(f"DocRoute: passage pick unusable reply ({why}) | {len(content)} chars, "
                       f"{result.get('output_tokens', '?')} output tokens | {content[:120]!r}")
    return choice
