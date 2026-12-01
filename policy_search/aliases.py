"""
policy_search/aliases.py — hand-written search words for each policy section.

Kept apart from privacy_policy.json so re-importing the policy never wipes
them. Keyed by section id (the section number, e.g. "5.2"). A section without
a number (the "Authentication for Order Information" subheading under 4) is
keyed as "title:<words from its title>", matched case-insensitively.

Words are matched after the same normalisation as the question (lowercase,
punctuation stripped, light plural/-ing/-ed folding), so "chats", "chat" and
"chatting" are one entry. Multi-word entries must appear as a phrase.

When the policy gains, loses or renumbers a section, update this file in the
same change: keys that no longer exist are logged at load and ignored.
"""

SECTION_ALIASES = {
    "1": [
        "who runs", "who operates", "who owns", "company behind", "who is behind", "behind this",
        "silfra", "silfra digital", "operator",
    ],
    "2": [
        "what data", "what information", "what info", "what do you collect",
        "data collected", "information collected", "collect",
    ],
    "2.1": ["product data", "catalog", "catalogue", "product information", "price"],
    "2.2": [
        "my message", "my chat", "chat history", "conversation history",
        "conversation", "what i type", "what i write", "sensitive", "what not to share",
        "card detail", "password",
    ],
    "2.3": [
        "order data", "order information", "my order", "billing", "shipping address",
        "my address", "customer information", "account",
    ],
    "2.4": ["licence", "license", "store information", "store owner data", "plan"],
    "2.5": [
        "browser storage", "local storage", "localstorage", "session storage",
        "my browser", "my device", "stored on my device", "saved in my browser",
    ],
    "2.6": ["log", "logs", "logging", "technical log", "ip address", "server log"],
    "3": [
        "use my data", "use my information", "why do you collect", "what for", "purpose",
        "how do you use", "inaccurate", "wrong answer", "accurate",
    ],
    "4": [
        "ai", "artificial intelligence", "llm", "language model", "mistral",
        "chatgpt", "openai", "gpt", "ai model", "which ai", "what ai",
    ],
    "title:authentication for order information": [
        "login", "log in", "sign in", "verify", "verification", "token",
        "logged in", "authentication", "need to log in", "need to sign in",
        "log in to see", "sign in to see", "logged in to see",
    ],
    "5": [
        "third party", "third parties", "share", "shared", "sharing", "sell",
        "sold", "advertiser", "who do you share",
    ],
    "5.1": ["backend", "server", "licence server", "license server", "silfra server"],
    "5.2": [
        "mistral", "ai company", "ai provider", "ai service", "sent to ai",
        "send to ai", "removed", "sanitised", "sanitized", "card number",
        "email removed", "phone number removed",
    ],
    "5.3": [
        "google font", "font", "voice", "voice input", "microphone", "speech",
        "whatsapp",
    ],
    "5.4": ["hosting", "hosted", "host", "bigrock", "cloudflare", "data centre", "data center"],
    "6": [
        "how long", "keep", "kept", "retain", "retention", "delete", "deletion",
        "erase", "remove my data", "remove my chat", "uninstall", "one month",
        "store my chat", "stored",
    ],
    "7": ["cookie", "tracking", "tracker", "track me"],
    "8": [
        "right", "my rights", "access my data", "copy of my data", "correct my data",
        "request", "gdpr", "dpdp", "ccpa", "opt out", "object", "withdraw consent",
    ],
    "9": [
        "secure", "security", "safe", "encrypted", "encryption", "hack", "hacked", "private",
        "breach", "protected",
    ],
    "10": [
        "country", "countries", "india", "abroad", "transfer", "where is my data",
        "where are your server", "located", "outside india", "international",
    ],
    "11": [
        "controller", "processor", "data controller", "data processor",
        "store owner", "responsible", "responsibility",
    ],
    "12": ["child", "children", "kid", "minor", "under 18", "age"],
    "13": ["down", "offline", "outage", "unavailable", "availability"],
    "14": ["change", "changes", "updated", "update the policy", "notify", "notice", "last updated"],
    "15": [
        "contact", "email you", "email address to", "reach you", "who do i ask", "get in touch", "dpo",
        "grievance", "complaint", "postal address",
    ],
}
