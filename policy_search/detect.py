"""
policy_search/detect.py — is this message a question about MiraQ's privacy policy?

Runs as a chat intercept before classification, so it must be conservative:
a false positive answers a shopping question with legal text. Anything these
rules miss still reaches the LLM fallback, which can resolve the
"privacy_policy" intent (rules + LLM backup, like human handoff).

Two kinds of cue:

  STRONG   — unambiguous on their own: "privacy" (not privacy screen/glass…),
             GDPR/DPDP/CCPA, "personal data", "data retention", Mistral,
             tracking cookies, browser/local storage, data sent to an AI or a
             third party, "delete my data/chats".
  QUESTION — "do you store/share/keep… my data/chats/messages…", "is my chat
             private/recorded…". These are dropped when the message also talks
             about orders, carts, products, delivery or returns, because
             "can you send my order details to my email" is an order request.

Out of scope by design: the STORE's own policies. "What's your return policy",
"shipping policy", "refund policy" have no privacy cue and are left alone.
"""

from __future__ import annotations

import re

PRIVACY_POLICY_SENTINEL = "__PRIVACY_POLICY__"

_STRONG_RE = re.compile(
    r"(?ix)"
    # privacy, but not the product sense (privacy screen, privacy glass, …)
    r"\bprivacy\b(?!\s+(?:screens?|glass|films?|fenc\w*|panels?|curtains?|blinds?|doors?|"
    r"partitions?|hedges?|shields?|filters?|covers?|tiles?|walls?|windows?|mesh|net\w*|"
    r"locks?|latch\w*|slats?|trellis\w*|lane|road|street|st|avenue|nagar|colony))"
    r"|\b(?:gdpr|dpdp|ccpa|dpo)\b"
    r"|\bpersonal\s+(?:data|information|info|details)\b"
    r"|\bdata\s+(?:protection|retention|deletion|privacy|security|breach(?:es)?|sharing|collection)\b"
    r"|\bmistral\b"
    r"|\b(?:copy|access|correction|deletion)\s+(?:of|to)\s+my\s+(?:personal\s+)?(?:data|information|info|chats?)\b"
    r"|\bresponsible\s+for\s+my\s+(?:personal\s+)?(?:data|information|info)\b"
    r"|\bautomated\s+decisions?\b|\bdo\s+not\s+track\b|\bglobal\s+privacy\s+control\b"
    r"|\btrain(?:s|ed|ing)?\s+(?:\w+\s+){0,2}?(?:on|with)\s+my\s+(?:data|chats?|messages?|conversations?)\b"
    r"|\b(?:local|session|browser)\s*storage\b"
    r"|\btracking\s+cookies?\b|\bcookies?\s+(?:policy|consent|banner|tracking)\b"
    r"|\b(?:use|uses|using|set|sets|store|stores)\s+(?:any\s+)?cookies\b"
    r"|\btrack(?:s|ed|ing)?\s+(?:me|us|users|shoppers|visitors|customers)\b"
    # sent/shared to an AI or third party
    r"|\b(?:sent|send|sending|shared|share|sharing|pass(?:ed|es)?|given|go(?:es)?|forwarded|sold|sell(?:ing)?)"
    r"\s+(?:\w+\s+){0,2}?(?:to|with)\s+(?:an?\s+|the\s+|any\s+|other\s+|some\s+)*"
    r"(?:ai\b|a\.i\.|llms?\b|third[-\s]?part(?:y|ies)|mistral|openai|chat\s?gpt|gpt|advertisers?|"
    r"marketers?|other\s+companies)"
    # delete / erase my data or chats
    r"|\b(?:delete|erase|remove|wipe|clear)\s+(?:all\s+)?(?:of\s+)?my\s+(?:personal\s+)?"
    r"(?:data|information|info|chats?|chat\s+history|history|conversations?|messages?)\b"
)

_QUESTION_RE = re.compile(
    r"(?ix)"
    r"\b(?:do|does|did|will|would|can|could|are|is|have|has)\s+"
    r"(?:you|u|miraq|it|they|anyone|someone|somebody|the\s+(?:chat|bot|assistant|ai|store)|"
    r"this\s+(?:chat|bot|assistant|ai|app|plugin))\s+"
    r"(?:\w+\s+){0,2}?"
    r"(?:store[sd]?|storing|save[sd]?|saving|keep(?:s|ing)?|kept|retain(?:s|ed|ing)?|"
    r"record(?:s|ed|ing)?|log(?:s|ged|ging)?|share[sd]?|sharing|sell(?:s|ing)?|sold|"
    r"collect(?:s|ed|ing)?|track(?:s|ed|ing)?|see|read|access(?:es|ed|ing)?|"
    r"send(?:s|ing)?|sent|use[sd]?|using|process(?:es|ed|ing)?|monitor(?:s|ed|ing)?)\b"
    r"|\b(?:is|are|was|were)\s+(?:my|this|the|our)\s+"
    r"(?:chats?|data|conversations?|messages?|information|info|details|history)\s+"
    r"(?:\w+\s+)?(?:private|secure|safe|encrypted|confidential|recorded|stored|saved|"
    r"deleted|protected|monitored|shared|sold|kept|logged|read)\b"
    r"|\bhow\s+long\s+(?:do|does|will|are|is)\s+(?:you|u|it|they|my|the|this)\b"
    r"|\b(?:what|which)\s+(?:ai|llm|model|language\s+model|ai\s+model)\b.*\b(?:use|using|run|powered|behind)\b"
    r"|\bwho\s+(?:can\s+)?(?:see|read|access)s?\s+(?:my|these|the|this)\s+"
    r"(?:chats?|messages?|conversations?|data|information|history)\b"
)

_OBJECT_RE = re.compile(
    r"(?i)\b(?:data|information|info|chats?|messages?|conversations?|history|"
    r"personal\s+details|details|e-?mail|phone(?:\s+number)?|ip(?:\s+address)?|cookies?|"
    r"anything|browser|device)\b"
)

# Present => QUESTION cues are ignored (STRONG cues still count).
_COMMERCE_RE = re.compile(
    r"(?i)\b(?:orders?|invoices?|receipts?|cart|basket|checkout|products?|items?|coupons?|"
    r"discounts?|prices?|deliver\w*|shipping|ship|returns?|refunds?|exchanges?|wishlist|"
    r"stock|catalog\w*|catalogue|sizes?|colou?rs?|samples?)\b"
)


def is_privacy_question(message: str) -> bool:
    if not message:
        return False
    text = message.strip()
    if text == PRIVACY_POLICY_SENTINEL:
        return True
    if _STRONG_RE.search(text):
        return True
    if _COMMERCE_RE.search(text):
        return False
    m = _QUESTION_RE.search(text)
    if not m:
        return False
    # "what AI do you use" / "who can see my chats" name their own subject.
    # Everything else ("do you keep…", "how long do you…") needs a privacy
    # object somewhere: "how long does it take" is not a privacy question.
    if m.group(0).lower().startswith(("what", "which", "who")):
        return True
    return _OBJECT_RE.search(text) is not None
