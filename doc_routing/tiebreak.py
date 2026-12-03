"""
doc_routing/tiebreak.py — Mistral decides the unclear cases.

Only called when the store's calibrated scores can't tell (the message sits
inside the learned "unsure" band). The prompt carries no fixed topic list: it
is built from what actually matched — the closest passages from the store's
documents and the closest phrases from its catalog.

Returns "document" | "products" | "both" | "neither", or None when the LLM is
off or fails (the caller then leaves the message to the normal shopping flow).

The shopper's message goes through the same _sanitize_for_llm as every other
LLM call (emails, phone and card numbers removed).
"""

from __future__ import annotations

import json
from typing import List, Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

ROUTES = ("document", "products", "both", "neither")

_SYSTEM = (
    "You route messages sent to an online store's chat assistant. "
    "The assistant can either (a) answer from the store's information documents, or "
    "(b) search and show products from the store's catalog. "
    "You are given the shopper's message, the closest document passages and the closest catalog matches. "
    'Reply with JSON only: {"route": "document"} when the message asks for information the documents answer; '
    '{"route": "products"} when the shopper wants to find, see, compare or buy products; '
    '{"route": "both"} when both are equally reasonable readings; '
    '{"route": "neither"} when neither fits.'
)


def tiebreak(message: str, doc_titles: List[str], catalog_phrases: List[str]) -> Optional[str]:
    try:
        from app_config import LLM_FALLBACK_ENABLED
        if not LLM_FALLBACK_ENABLED:
            return None
        from llm_fallback import LLMClient, _extract_json_object, _sanitize_for_llm
        user = (
            f"Shopper message: {_sanitize_for_llm(message)}\n\n"
            "Closest document passages:\n" + "\n".join(f"- {t}" for t in doc_titles[:3]) + "\n\n"
            "Closest catalog matches:\n" + "\n".join(f"- {p}" for p in catalog_phrases[:3])
        )
        content = LLMClient().chat_completion(_SYSTEM, user).get("content") or ""
        route = str(json.loads(_extract_json_object(content)).get("route", "")).strip().lower()
        return route if route in ROUTES else None
    except Exception as e:
        logger.warning(f"DocRoute: tie-breaker unavailable ({type(e).__name__}: {e})")
        return None
