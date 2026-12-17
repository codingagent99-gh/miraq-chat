"""
handlers/document_handler.py — replies built from a document passage.

  answer   intro + the passage heading (or FAQ question) and the run of it
           that answers the question, word for word + a "Read more" link when
           the document has a page. When that passage points elsewhere in its
           document ("contact details provided below"), the part it points to
           follows under its own heading (doc_routing/route.py _referred). The quote stays in the document's own
           words in every language: metadata.verbatim (translation/turn.py
           translates only the text around it). A run longer than one reply
           (policy_search/match.py QUOTE_BUDGET) comes in chunks: the first
           now, the rest one per "Show more" (doc_routing/more.py).
  menu     a question about a whole document: its section headings as chips,
           MENU_PAGE at a time with "More topics" for the rest (a WhatsApp
           list holds 10 rows, Instagram 13 quick replies); the one chosen is
           quoted next turn (doc_routing/more.py). An opening section whose
           heading is just the document's title is offered as "Introduction".
  not found  the top passages are about the topic but none of them answers
           the question (doc_routing/pick.py): say so, and offer a person —
           the "Talk to a person" chip is picked up by the human-handoff
           check (WhatsApp link on the web, in-chat handoff on Instagram).
  choice   the message fits a document AND products: ask the shopper which
           they meant. Fixed button labels (see no_results_choice_handler for
           why labels must not carry variable text); the answer is stashed in
           conversation.context_data["pending_doc_choice"] and resolved next
           turn by doc_routing/choice.py.

A body's "pending" (more chunks, or a menu) is stashed by respond() in
conversation.context_data for the next turn; any document reply without one
clears an older stash. Session commit is the caller's job (_finalize_turn).
"""

from __future__ import annotations

import time
from urllib.parse import urlparse

from flask import jsonify

from handlers.chat_utils import default_pagination

INTENT = "document_question"
FLOW_STATE_CHOICE = "awaiting_doc_or_products"

CHOICE_DOCUMENT = "What it says"
CHOICE_PRODUCTS = "Show products"
CHOICE_OTHER = "Something else"

CHIP_SHOW_MORE = "Show more"
_AFTER_ANSWER_CHIPS = ["Browse Products", "Track my order"]
MENU_PAGE = 9       # section chips per menu reply, + "More topics": fits a WhatsApp list (10 rows)
CHIP_MORE_TOPICS = "More topics"
INTRO_TITLE = "Introduction"
_NOT_FOUND_CHIPS = ["Talk to a person", "Browse Products"]


def _host(url: str) -> str:
    host = urlparse(url or "").hostname or ""
    return (host[4:] if host.startswith("www.") else host) or "more"


def _with_more(body: dict, rest: list, heading: str, document: dict) -> dict:
    if rest:
        body["suggestions"] = [CHIP_SHOW_MORE] + list(_AFTER_ANSWER_CHIPS)
        body["pending"] = {"more": rest, "heading": heading, "document": document}
    return body


def _referred_quote(also) -> tuple:
    """(quote text, metadata) for the part a passage points to: one reply's
    worth, under its heading. It never gets a "Show more" of its own."""
    from policy_search.match import QUOTE_MAX, quote_chunks
    first, last, leads = also.span
    chunks = quote_chunks(also.pieces, first, last, leads, budget=QUOTE_MAX) or [""]
    return (f"**{also.unit.heading}**\n\n{chunks[0]}",
            {"passage": also.unit.key, "pieces": [first, last]})


def answer_body(match, also=None) -> dict:
    """also: the part of the same document that match points to (or None)."""
    from policy_search.match import quote_chunks
    u = match.unit
    if u.is_faq:
        intro = "Here's the answer from the store's FAQ:"
    elif u.source == "store":
        intro = f"Here's what the store's {u.doc_title} says:"
    else:
        intro = f"Here's what the {u.doc_title} says:"
    first, last, leads = match.span
    chunks = quote_chunks(match.pieces, first, last, leads) or [""]
    quote = f"**{u.heading}**\n\n{chunks[0]}"
    referred = None
    if also is not None:
        also_quote, referred = _referred_quote(also)
        quote = f"{quote}\n\n{also_quote}"       # one verbatim block: translation leaves both alone
    parts = [intro, quote]
    document = {"source": u.source, "doc": u.doc_title, "passage": u.key}
    meta = {"document": {**document, "faq": u.is_faq, "similarity": round(match.d, 3),
                         "pieces": [first, last], "parts": len(chunks)},
            "verbatim": quote}
    if referred is not None:
        meta["document"]["referred"] = referred
    if u.link:
        parts.append(f"Read more: [{_host(u.page_url or u.link)}]({u.link})")
        meta["document"]["button"] = {"label": f"Read the {u.doc_title}"[:60], "short": "Read more",
                                      "url": u.link}
        document["link"] = u.link
    body = {"bot_message": "\n\n".join(parts), "suggestions": list(_AFTER_ANSWER_CHIPS), "metadata": meta}
    return _with_more(body, chunks[1:], u.heading, document)


def more_body(pending: dict) -> dict:
    """The next chunk of a quote that didn't fit one reply."""
    rest = list(pending.get("more") or [])
    document = dict(pending.get("document") or {})
    quote = f"**{pending.get('heading') or ''}** (continued)\n\n{rest[0]}"
    meta = {"document": {**{k: v for k, v in document.items() if k != "link"}, "continued": True},
            "verbatim": quote}
    parts = [quote]
    if not rest[1:] and document.get("link"):
        parts.append(f"Read more: [{_host(document['link'])}]({document['link']})")
    body = {"bot_message": "\n\n".join(parts), "suggestions": list(_AFTER_ANSWER_CHIPS), "metadata": meta}
    return _with_more(body, rest[1:], pending.get("heading") or "", document)


def menu_body(doc_title: str, units: list) -> dict:
    """A question about a whole document: offer its sections, every one of
    them, a page at a time (menu_page())."""
    options, seen = [], set()
    for u in units:
        title = " ".join((u.heading or u.title or "").split())
        if title.casefold() == " ".join(doc_title.split()).casefold():
            title = INTRO_TITLE             # the opening part, headed by the document's own title
        if title and title.casefold() not in seen:
            seen.add(title.casefold())
            options.append({"title": title, "key": u.key})
    return menu_page({"menu": options, "doc": doc_title}, 0)


def menu_page(pending: dict, page_no: int) -> dict:
    """Page page_no of a menu: MENU_PAGE topics, then "More topics" while any
    are left. A topic from any page can still be typed by name."""
    options, doc_title = pending["menu"], pending.get("doc") or "document"
    total = len(options)
    start = page_no * MENU_PAGE if 0 <= page_no * MENU_PAGE < total else 0
    shown = options[start:start + MENU_PAGE]
    end = start + len(shown)
    if total <= MENU_PAGE:
        text = f"The {doc_title} covers several topics. Which part would you like to see?"
    elif start == 0:
        text = (f"The {doc_title} covers {total} topics ({start + 1}–{end} shown). "
                f"Which part would you like to see?")
    else:
        text = f"More topics in the {doc_title} ({start + 1}–{end} of {total}):"
    chips = [o["title"] for o in shown] + ([CHIP_MORE_TOPICS] if end < total else [])
    return {
        "bot_message": text,
        "suggestions": chips,
        "metadata": {"document": {"menu": True, "doc": doc_title, "passages": [o["key"] for o in shown],
                                  "topics": total}},
        "pending": {"menu": options, "doc": doc_title, "menu_page": start // MENU_PAGE},
    }


def not_found_body(match) -> dict:
    passages = [match.unit.key] + [m.unit.key for m in match.others]
    return {
        "bot_message": ("I couldn't find an answer to that in the store's information pages. "
                        "Our team can help you with it directly."),
        "suggestions": list(_NOT_FOUND_CHIPS),
        "metadata": {"document": {"not_found": True, "passages": passages}},
    }


def choice_body(match) -> dict:
    return {
        "bot_message": (f"I can answer that from the {match.unit.doc_title}, "
                        f"or show you matching products. Which would you like?"),
        "suggestions": [CHOICE_DOCUMENT, CHOICE_PRODUCTS, CHOICE_OTHER],
        "metadata": {"document": {"choice": True, "doc": match.unit.doc_title, "passage": match.unit.key}},
        "flow_state": FLOW_STATE_CHOICE,
    }


def respond(conversation, page, start_time, body: dict):
    from doc_routing import more as more_mod
    pending = body.get("pending")
    if pending:
        pending = {**pending, "chips": list(body.get("suggestions") or [])}
    ctx = more_mod.stash(conversation.context_data, pending)
    if ctx != (conversation.context_data or {}):
        from sqlalchemy.orm.attributes import flag_modified
        conversation.context_data = ctx
        flag_modified(conversation, "context_data")
    meta = dict(body.get("metadata") or {})
    meta["response_time_ms"] = round((time.time() - start_time) * 1000)
    payload = {
        "success": True,
        "bot_message": body["bot_message"],
        "intent": INTENT,
        "products": [],
        "suggestions": body.get("suggestions") or [],
        "session_id": str(conversation.id),
        "metadata": meta,
        "pagination": default_pagination(page),
    }
    if body.get("flow_state"):
        payload["flow_state"] = body["flow_state"]
        meta["flow_state"] = body["flow_state"]
    return jsonify(payload), 200
