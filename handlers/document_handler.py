"""
handlers/document_handler.py — replies built from a document passage.

  answer   intro + the passage heading (or FAQ question) and its best 1–3
           paragraphs word for word + a "Read more" link when the document
           has a page. The quote stays in the document's own words in every
           language: metadata.verbatim (translation/turn.py translates only
           the text around it).
  choice   the message fits a document AND products: ask the shopper which
           they meant. Fixed button labels (see no_results_choice_handler for
           why labels must not carry variable text); the answer is stashed in
           conversation.context_data["pending_doc_choice"] and resolved next
           turn by doc_routing/choice.py.

Session commit is the caller's job (_finalize_turn).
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

_AFTER_ANSWER_CHIPS = ["Browse Products", "Track my order"]


def _host(url: str) -> str:
    host = urlparse(url or "").hostname or ""
    return (host[4:] if host.startswith("www.") else host) or "more"


def answer_body(match) -> dict:
    u = match.unit
    if u.is_faq:
        intro = "Here's the answer from the store's FAQ:"
    elif u.source == "store":
        intro = f"Here's what the store's {u.doc_title} says:"
    else:
        intro = f"Here's what the {u.doc_title} says:"
    quote = f"**{u.heading}**\n\n" + "\n\n".join(match.paragraphs)
    parts = [intro, quote]
    meta = {"document": {"source": u.source, "doc": u.doc_title, "passage": u.key,
                         "faq": u.is_faq, "similarity": round(match.d, 3)},
            "verbatim": quote}
    if u.link:
        parts.append(f"Read more: [{_host(u.page_url or u.link)}]({u.link})")
        meta["document"]["button"] = {"label": f"Read the {u.doc_title}"[:60], "short": "Read more",
                                      "url": u.link}
    return {"bot_message": "\n\n".join(parts), "suggestions": list(_AFTER_ANSWER_CHIPS), "metadata": meta}


def choice_body(match) -> dict:
    return {
        "bot_message": (f"I can answer that from the {match.unit.doc_title}, "
                        f"or show you matching products. Which would you like?"),
        "suggestions": [CHOICE_DOCUMENT, CHOICE_PRODUCTS, CHOICE_OTHER],
        "metadata": {"document": {"choice": True, "doc": match.unit.doc_title, "passage": match.unit.key}},
        "flow_state": FLOW_STATE_CHOICE,
    }


def respond(conversation, page, start_time, body: dict):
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
