"""
policy_search — answer shoppers' questions from the MiraQ Shopper privacy policy.

    document.py   the backend's copy of the policy (privacy_policy.json)
    aliases.py    hand-written search words per section
    match.py      find the best 1–3 paragraphs for a question
    detect.py     is this message a privacy question? (chat intercept)

The reply is built in handlers/policy_handler.py. The copy is refreshed with
tools/import_policy.py whenever the published policy changes.
"""

from policy_search.detect import PRIVACY_POLICY_SENTINEL, is_privacy_question
from policy_search.document import DEFAULT_POLICY_URL, get_policy

__all__ = ["PRIVACY_POLICY_SENTINEL", "is_privacy_question", "DEFAULT_POLICY_URL", "get_policy"]
