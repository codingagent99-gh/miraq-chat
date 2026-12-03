"""
doc_routing/choice.py — the shopper's answer to "document or products?".

Called at the top of chat() when the conversation is in
awaiting_doc_or_products. Whatever happens, the stash is cleared and the
conversation goes back to idle:

  "What it says"      -> ("document", <stashed answer body>)
  "Show products"     -> ("products", <the original message>)  run it through the
                         normal shopping flow, with document routing skipped
  anything else       -> ("other", None)  carry on with what they typed
"""

from __future__ import annotations

from typing import Optional, Tuple

from handlers.document_handler import CHOICE_DOCUMENT, CHOICE_PRODUCTS

STASH_KEY = "pending_doc_choice"


def stash(context_data: dict, original_message: str, answer: dict) -> dict:
    ctx = dict(context_data or {})
    ctx[STASH_KEY] = {"message": original_message, "answer": answer}
    return ctx


def resolve(message: str, context_data: dict) -> Tuple[str, Optional[object]]:
    pending = (context_data or {}).pop(STASH_KEY, None) or {}
    said = " ".join((message or "").split()).strip().lower()
    if said == CHOICE_DOCUMENT.lower() and pending.get("answer"):
        return "document", pending["answer"]
    if said == CHOICE_PRODUCTS.lower() and pending.get("message"):
        return "products", pending["message"]
    return "other", None
