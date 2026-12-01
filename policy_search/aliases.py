"""
policy_search/aliases.py — hand-written search words for each policy section.

Kept apart from the policy copy so re-importing the Word file never wipes
them. Keyed by section TITLE, not number, so renumbering the policy doesn't
send questions to the wrong section:

    "title:data retention"                   first section whose title contains it
    "title:collected automatically|logs"     alternatives, first one that matches

(A plain section number, e.g. "7", still works but breaks on renumbering.)

Tuned to "MiraQ Shopper Agent Privacy Policy" (18 sections, Dec 2026).
Words are matched after the same normalisation as the question (lowercase,
punctuation stripped, light plural/-ing/-ed folding), so "chats", "chat" and
"chatting" are one entry. Multi-word entries must appear as a phrase.

When a section is added, removed or renamed, check this file in the same
change: keys that match no section are logged once at load and ignored.
"""

SECTION_ALIASES = {
    "title:introduction": [
        "who runs", "who operates", "who owns", "company behind", "who is behind", "behind this",
        "silfra", "silfra digital", "operator", "who made", "who built",
    ],
    "title:two categories": ["store data", "shopper data", "categories of data", "your role", "different roles"],
    "title:information we collect": [
        "what data", "what information", "what info", "what do you collect", "what does it collect",
        "data collected", "information collected", "collect", "personal data", "personal information",
    ],
    "title:information you provide|chat messages": [
        "what i type", "what i write", "what i say", "sensitive",
        "what not to share", "card detail", "card number", "password", "email address", "phone number",
    ],
    "title:collected automatically|technical logs": [
        "technical", "log", "logs", "logging", "ip address", "device", "record", "recorded",
        "record my conversation", "what i click", "usage data",
    ],
    "title:information from the store|order and customer": [
        "order data", "order information", "my order", "see my order", "see my orders", "order history",
        "my address", "billing", "shipping address", "account", "customer information", "my name",
        "product data", "catalog", "catalogue",
    ],
    "title:how we use": [
        "use my data", "use my information", "why do you collect", "what for", "purpose",
        "how do you use", "inaccurate", "wrong answer", "accurate", "mistake",
    ],
    "title:ai providers|ai processing": [
        "ai", "artificial intelligence", "llm", "language model", "mistral", "chatgpt", "openai", "gpt",
        "ai model", "which ai", "what ai", "sent to ai", "send to ai", "ai company", "ai provider",
        "ai service", "chat sent to ai", "message sent to ai", "train", "training", "train ai", "model training", "used for training",
        "removed", "sanitised", "sanitized", "translation",
    ],
    "title:aggregated": ["statistic", "analytics", "metrics", "anonymized", "anonymised", "usage metrics",
                         "aggregate", "aggregated"],
    "title:cookies": [
        "cookie", "tracking", "tracker", "track me", "browser storage", "local storage", "localstorage",
        "session storage", "my browser", "my device", "stored on my device", "saved in my browser",
        "advertising", "ads",
    ],
    "title:sharing": [
        "third party", "third parties", "share", "shared", "sharing", "sell", "sold", "advertiser",
        "who do you share", "who sees", "given to", "passed to", "sale of the business",
    ],
    "title:international": [
        "where is my data", "where are your server", "where do you store", "where is it stored",
        "stored in india", "india", "mumbai", "country", "countries", "abroad", "transfer",
        "outside india", "located", "international", "server location",
    ],
    "title:retention": [
        "how long", "keep", "kept", "retain", "retention", "delete", "deletion", "erase",
        "remove my data", "remove my chat", "delete my chat", "uninstall", "30 days", "one month",
        "store my chat", "stored for",
    ],
    "title:security": [
        "secure", "security", "safe", "encrypted", "encryption", "hack", "hacked", "breach",
        "protected", "protect", "private", "confidential",
    ],
    "title:rights": [
        "right", "my rights", "access my data", "copy of my data", "correct my data", "fix my data",
        "request", "gdpr", "dpdp", "ccpa", "opt out", "object", "withdraw consent", "consent",
        "turn off", "stop using my data",
    ],
    "title:complaints": ["complaint", "complain", "grievance", "inquiry", "enquiry", "report a problem",
                         "unhappy", "dispute"],
    "title:legal compliance|disclosure": [
        "police", "with the police", "to the police", "law enforcement", "court", "government", "authorities", "authority", "legal request",
        "subpoena", "warrant", "lawful request",
    ],
    "title:children": ["child", "children", "kid", "kids", "minor", "under 13", "under 18", "age", "teen"],
    "title:third-party links|links": ["link", "links", "other website", "external site", "click a link"],
    "title:automated decision": [
        "automated", "automated decision", "automatic decision", "profiling", "profile me",
        "decide about me", "decisions about me", "human review",
    ],
    "title:do not track": ["do not track", "dnt", "global privacy control", "gpc", "opt out of tracking",
                           "opt-out"],
    "title:changes": ["change", "changes", "changed", "updated", "update the policy", "new version",
                      "notify", "notice", "last updated"],
    "title:processor|roles": [
        "controller", "processor", "data controller", "data processor", "store owner", "responsible",
        "responsibility", "who is responsible", "on behalf",
    ],
    "title:contact": [
        "contact", "email you", "reach you", "who do i ask", "get in touch", "dpo", "postal address",
        "company address", "phone you", "your address",
    ],
}
