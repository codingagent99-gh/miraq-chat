"""
doc_routing/more.py — the turn after a document answer that offered more:

  "Show more"        the next chunk of a quote too long for one reply
  a section heading  from the menu shown for a question about a whole document
  "More topics"      the menu's next page of section headings

The offer is stashed in conversation.context_data[STASH_KEY] by
handlers/document_handler.respond() and lives for exactly one turn: resolve()
always clears it, and anything that isn't one of the offered options carries
on through the normal flow as if nothing had been offered.

The shopper's words are matched, not a button id, so it works however they
answer: tapping a chip (web; WhatsApp sends the chip text), the Instagram
webhook's numbered list (it forwards the option text, or the bare number once
its own 15-minute record has expired), or typing "show more" or the heading.
A bare number is read against the chips offered, in order.
"""

from __future__ import annotations

from typing import Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

STASH_KEY = "pending_doc_more"
_MORE_WORDS = {"show more", "more", "continue", "show me more", "read more", "next"}
_MORE_TOPICS_WORDS = {"more topics", "more", "next", "other topics", "show more topics"}


def _norm(text: str) -> str:
    return " ".join((text or "").split()).strip().strip(".!?").casefold()


def stash(context_data: Optional[dict], pending: Optional[dict]) -> dict:
    """context_data with this turn's offer (or none) in place of the last one."""
    ctx = dict(context_data or {})
    if pending:
        ctx[STASH_KEY] = pending
    else:
        ctx.pop(STASH_KEY, None)
    return ctx


def _said(message: str, pending: dict) -> str:
    said = _norm(message)
    chips = pending.get("chips") or []
    if said.isdigit() and 1 <= int(said) <= len(chips):
        said = _norm(chips[int(said) - 1])
    return said


def resolve(*, tenant, store_loader, conversation, user_context: dict, message: str,
            page, start_time):
    """A response for "Show more" / a menu choice, else None (stash cleared)."""
    pending = user_context.pop(STASH_KEY, None)
    from sqlalchemy.orm.attributes import flag_modified
    conversation.context_data = user_context
    flag_modified(conversation, "context_data")
    if not isinstance(pending, dict):
        return None
    try:
        from handlers.document_handler import answer_body, menu_page, more_body, respond
        said = _said(message, pending)
        if pending.get("more") and said in _MORE_WORDS:
            return respond(conversation, page, start_time, more_body(pending))
        if pending.get("menu") and said in _MORE_TOPICS_WORDS:
            return respond(conversation, page, start_time,
                           menu_page(pending, int(pending.get("menu_page") or 0) + 1))
        for option in pending.get("menu") or []:
            if _norm(option.get("title")) != said:
                continue
            from doc_routing.context import get_context
            ctx = get_context(tenant, store_loader)
            docs = ctx.docs if ctx is not None else None
            keys = [u.key for u in docs.units] if docs is not None else []
            if option.get("key") not in keys:
                logger.info(f"DocRoute: menu section {option.get('key')} no longer indexed")
                return None
            ui = keys.index(option["key"])
            if ui in (ctx.hidden_units or ()):
                return None
            return respond(conversation, page, start_time, answer_body(docs.match_for(ui)))
    except Exception as e:
        logger.warning(f"DocRoute: follow-up not answered | {type(e).__name__}: {e}", exc_info=True)
    return None
