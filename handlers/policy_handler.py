"""
handlers/policy_handler.py — answer a shopper's privacy question by quoting
the MiraQ Shopper privacy policy.

Reached two ways (routes/chat.py):
  * the policy_search.is_privacy_question() intercept, before classification
  * the LLM fallback resolving intent "privacy_policy" for phrasings the
    rules missed (from_llm=True)

Replies:
  answer       intro + the matching section's heading and best 1–3 paragraphs,
               word for word + a link to that section of the policy
  overview     "show me your privacy policy" — the link, plus example questions
  no_match     a privacy question the policy text doesn't answer — say so,
               link the whole policy and give the privacy contact email
  unavailable  the policy copy isn't loaded (LLM path only; the intercept
               falls through to normal chat instead)

The quote is never paraphrased or translated: metadata.verbatim carries it and
translation/turn.py translates only the text around it. Its link text is the
site's host name ("silfratech.com"), which reads the same in any language.

Flow state is untouched — a shopper mid-order can ask and carry on. Session
commit is the caller's job (_finalize_turn), as with the other handlers.
"""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import urlparse

from flask import jsonify

from chat_logger import get_logger
from handlers.chat_utils import default_pagination
from policy_search.document import DEFAULT_POLICY_URL, PolicyDoc, get_policy
from policy_search.match import index_for, is_general_request

logger = get_logger("miraq_chat")

INTENT = "privacy_policy"

# Every chip here must itself be detected by is_privacy_question()
# (pinned by a test), or tapping it would fall through to shopping search.
EXAMPLE_QUESTIONS = [
    "What data do you collect?",
    "Is my chat sent to AI?",
    "How long do you keep my chats?",
]
_AFTER_ANSWER_CHIPS = ["Browse Products", "Track my order"]


def _link_line(url: str) -> str:
    host = urlparse(url).hostname or ""
    host = (host[4:] if host.startswith("www.") else host) or "privacy policy"
    return f"Read the full privacy policy: [{host}]({url})"


def build_policy_reply(message: str, doc: Optional[PolicyDoc]) -> dict:
    """The reply body (no session/timing fields). Pure, so it is easy to test."""
    if doc is None:
        return {
            "bot_message": (
                "I can't look that up right now, but you can read our privacy policy here.\n\n"
                + _link_line(DEFAULT_POLICY_URL)
            ),
            "suggestions": list(_AFTER_ANSWER_CHIPS),
            "metadata": {"policy": {"result": "unavailable", "url": DEFAULT_POLICY_URL}},
        }

    if is_general_request(message):
        return {
            "bot_message": (
                "Our privacy policy explains what MiraQ does with your information "
                "when you use this chat.\n\n"
                + _link_line(doc.url)
                + "\n\nYou can also ask me about it here — for example, one of these:"
            ),
            "suggestions": list(EXAMPLE_QUESTIONS),
            "metadata": {"policy": {"result": "overview", "url": doc.url,
                                    "last_updated": doc.last_updated}},
        }

    match = index_for(doc).search(message)
    if match is None:
        contact = (f"\n\nFor anything it doesn't cover, you can email {doc.contact_email}."
                   if doc.contact_email else "")
        return {
            "bot_message": (
                "I couldn't find an answer to that in our privacy policy.\n\n"
                + _link_line(doc.url) + contact
            ),
            "suggestions": list(EXAMPLE_QUESTIONS),
            "metadata": {"policy": {"result": "no_match", "url": doc.url,
                                    "last_updated": doc.last_updated}},
        }

    sec = match.section
    url = doc.link_to(sec)
    quote = f"**{sec.heading}**\n\n" + "\n\n".join(match.paragraphs)
    return {
        "bot_message": (
            "Here's what our privacy policy says about that:\n\n"
            + quote + "\n\n" + _link_line(url)
        ),
        "suggestions": list(_AFTER_ANSWER_CHIPS),
        "metadata": {
            "policy": {"result": "answer", "section": sec.id, "score": match.score,
                       "url": url, "last_updated": doc.last_updated},
            # Exact substring of bot_message that translation must leave alone.
            "verbatim": quote,
        },
    }


def handle_policy_question(conversation, page, start_time, message, from_llm: bool = False):
    """
    Build the policy reply for this turn.

    Returns None on the intercept path when the policy copy isn't loaded, so
    the caller carries on with normal chat (the feature is simply off). On the
    LLM path there is nowhere better to go, so it answers "unavailable".
    """
    doc = get_policy()
    if doc is None and not from_llm:
        return None

    body = build_policy_reply(message, doc)
    info = body["metadata"]["policy"]
    logger.info(
        f"PolicySearch: result={info['result']} section={info.get('section')} "
        f"score={info.get('score')} via={'llm' if from_llm else 'rules'}"
    )

    body["metadata"]["response_time_ms"] = round((time.time() - start_time) * 1000)
    return jsonify({
        "success": True,
        "bot_message": body["bot_message"],
        "intent": INTENT,
        "products": [],
        "suggestions": body["suggestions"],
        "session_id": str(conversation.id),
        "metadata": body["metadata"],
        "pagination": default_pagination(page),
    }), 200
