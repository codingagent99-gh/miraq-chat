"""
ecommerce/unsupported.py — Graceful degradation for intents that have no
Shopify implementation.

Why this exists
───────────────
``ShopifyEndpoints`` returns ``WooAPICall(surface="shopify_admin")`` stubs for
~25 methods that were never wired to an executor ("Phase D"). Nothing
dispatches that surface, so those calls used to fall through to
``woo_client``, which resolves the stub's placeholder endpoint against
``WOO_BASE_URL`` — i.e. a Shopify deployment firing HTTP requests at a
WooCommerce store.

Two layers prevent that now:

1. **Hard backstop** — ``woo_client.execute()`` refuses to issue *any* request
   when ``ECOMMERCE_BACKEND == "shopify"``. That is the single true choke
   point: ~25 call sites across handlers, parsers and routes call
   ``woo_client`` directly, bypassing ``chat.py::_execute_api_calls``
   entirely, and ``execute_all()`` delegates to ``execute()``. Guarding there
   makes the "no WooCommerce request from a Shopify deployment" guarantee
   structural rather than a property of every caller remembering to check.

2. **Friendly messaging** — this module. ``chat.py`` checks the built calls
   *before* execution and, when the turn depends on an unsupported surface,
   answers with a clear, human explanation instead of letting the user watch a
   request fail into a generic "no results" reply.

Scope note: the supported set is deliberately narrow (core shopper flows —
search/browse, cart, checkout, order history/tracking/reorder). Everything
else degrades here rather than half-working. Upgrading an intent later means
implementing it and removing its entry — no other change required.
"""

from models import Intent
from reply_texts import reply_text

# Surfaces that have no Shopify executor. Any call carrying one of these on a
# Shopify deployment cannot be fulfilled.
UNSUPPORTED_SURFACES = frozenset({"shopify_admin", "custom_plugin", "admin"})

_DEFAULT_KEY = "unsupported.default"

_DEFAULT_SUGGESTIONS = ["Browse products", "Show my orders", "View cart"]

# Intent → (reply key, suggestions); the text is in reply_texts.py. Written to
# be honest about the limitation and immediately useful — every message offers
# a route the user CAN take.
_MESSAGES = {
    Intent.DISCOUNT_INQUIRY: (
        "unsupported.discounts",
        ["Browse products", "Show me the catalogue"],
    ),
    Intent.CLEARANCE_PRODUCTS: (
        "unsupported.clearance",
        ["Browse products", "Show me the catalogue"],
    ),
    Intent.PROMOTIONS: (
        "unsupported.promotions",
        ["Browse products", "View cart"],
    ),
    Intent.UPDATE_CUSTOMER: (
        "unsupported.update_account",
        ["Browse products", "View cart", "Checkout"],
    ),
    Intent.FETCH_CUSTOMER: (
        "unsupported.account_details",
        ["Browse products", "Show my orders"],
    ),
    Intent.PRODUCT_TYPES: (
        "unsupported.product_types",
        ["Show me the catalogue", "Browse products"],
    ),
    Intent.BULK_ORDER: (
        # Fires only for the rep multi-recipient flow (company scoping,
        # recipient rosters, address pickers) — see the role check in
        # routes/chat.py right before this module is consulted. Ordinary
        # multi-line ordering ("order 2 Harmony, 1 Marigold chip card") is
        # supported and never reaches this message.
        "unsupported.order_for_others",
        ["Browse products", "View cart"],
    ),
}


def find_unsupported_call(api_calls):
    """Return the first call that cannot be executed on Shopify, else None.

    Only meaningful on a Shopify deployment — callers must check the backend
    first (see ``chat.py``). Kept backend-agnostic here so the policy stays
    testable in isolation.
    """
    for call in api_calls or []:
        if getattr(call, "surface", "") in UNSUPPORTED_SURFACES:
            return call
    return None


def message_for(intent):
    """Return (message, suggestions) for an unsupported intent."""
    key, suggestions = _MESSAGES.get(intent, (_DEFAULT_KEY, _DEFAULT_SUGGESTIONS))
    return reply_text(key), list(suggestions)