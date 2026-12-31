"""
handlers/small_talk.py: fixed replies for messages that aren't a store request.

When the classifier finds no intent, the message is one of the types below.
Each type has a fixed reply (editable, reply_texts.py) and a confidence: high
when MiraQ knows what the message is, 0 when it doesn't or can't help.

Common wordings are matched here (match_small_talk()), with no LLM call. For
the rest, the LLM only picks the type (llm_fallback.py); it doesn't write the
reply. Greetings use Intent.GREETING and the store's welcome message.
"""

import re

GREETING = "greeting"

# type -> (reply key, confidence)
REPLIES = {
    "wellbeing":   ("smalltalk.wellbeing", 1.0),
    "about_bot":   ("smalltalk.about_bot", 1.0),
    "thanks":      ("smalltalk.thanks", 1.0),
    "goodbye":     ("smalltalk.goodbye", 1.0),
    "small_talk":  ("smalltalk.other", 1.0),
    "not_for_bot": ("general.not_for_bot", 0.0),
    "unclear":     ("general.unclear", 0.0),
}

_HELLO = r"(hi+|hello|hey+|hola|namaste|greetings|howdy)"
_GOOD_DAY = r"good (morning|afternoon|evening|day)"
_THANKS = r"(ok |okay )?(thanks?|thank you|thx|ty)"

# How a message to a person opens: "Hi <name>", "Sure <name>", "Thanks <name>".
OPENING_RE = re.compile(rf"\s*(?:{_HELLO}|{_GOOD_DAY}|{_THANKS}|dear|sure|yes|ok|okay)\s+", re.I)

# The WHOLE message must match, so "how are you shipping this?" or "thanks,
# show me marble" are never taken for small talk.
_PATTERNS = {
    GREETING: (
        _HELLO + r"( there| everyone| all| team)?",
        _GOOD_DAY,
    ),
    "wellbeing": (
        r"((hi|hello|hey) )?how are (you|things)( doing)?( today)?",
        r"how('s| is) it going",
        r"what'?s up",
    ),
    "about_bot": (
        r"(who|what) are you",
        r"what('s| is) your name",
        r"are you (a |an )?(bot|ai|robot|assistant|chatbot)",
        r"what (can|do) you do",
        r"how can you help( me)?",
    ),
    "thanks": (
        _THANKS + r"( (a lot|so much|very much|you))?",
        r"much appreciated",
    ),
    "goodbye": (
        r"(ok |okay )?(bye|bye bye|goodbye|good bye)",
        r"see you( later| soon)?",
        r"have a (good|nice|great) (day|one|evening)",
        r"take care",
    ),
}
_COMPILED = [(kind, re.compile(p)) for kind, patterns in _PATTERNS.items() for p in patterns]


def match_small_talk(message: str):
    """The type of a message that is only small talk, else None."""
    text = re.sub(r"[^\w\s']", " ", (message or "").lower().replace("\u2019", "'"))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return next((kind for kind, rx in _COMPILED if rx.fullmatch(text)), None)