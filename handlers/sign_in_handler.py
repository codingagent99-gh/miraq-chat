"""
handlers/sign_in_handler.py - "sign in" / "log in" typed in the chat.

A bare sign-in request names nothing the classifier knows, so before this it
went through document search (where "verify your identity" in a privacy
policy scored close) and the LLM fallback, and got a different reply almost
every time: a policy quote, the Sign in button, an LLM-written "I can't help
with sign-in", or "I couldn't understand that".

Now it is caught with the other intercepts (like "talk to a person") and
always gets the same reply from routes/chat.py (_sign_in_request_reply):
  - Instagram / WhatsApp guest: the chat Sign in button (or "not available
    here" when the store has no chat sign-in)
  - already signed in: "You're already signed in"
  - website guest: a link to the store's own login page

Only whole messages that are a sign-in request match, so "sign in problems",
"can't log in to checkout" or a product name never do. "Sign out" / "log out"
are separate commands (channel_link.UNLINK_COMMANDS).
"""

import re

_SIGN_IN_RE = re.compile(
    r"(?i)^\s*(?:please\s+)?"
    r"(?:(?:i\s+(?:want|need|would\s+like)\s+to|i'?d\s+like\s+to|let\s+me|can\s+i|"
    r"how\s+(?:do|can)\s+i|help\s+me)\s+)?"
    r"(?:"
    r"(?:sign|log)\s*-?\s*(?:in|on)(?:\s+(?:to|into)\s+(?:my\s+)?account)?"
    r"|(?:sign|log)\s+me\s+in"
    r"|(?:connect|link)\s+my\s+account"
    r")"
    r"(?:\s+please)?\s*[.!?]*\s*$"
)


def is_sign_in_request(message: str) -> bool:
    """True when the whole message asks to sign in ("sign in", "Login",
    "log me in", "how do I sign in?", "connect my account")."""
    return bool(message) and bool(_SIGN_IN_RE.match(message))