"""
Cart support for messaging channels (Shopify and WooCommerce).

WHY THIS EXISTS
    A Shopify cart is a browser cookie, and the widget's SHOPIFY_ADD_TO_CART
    action runs in that browser. A shopper on Instagram/WhatsApp has no such
    session, so the action goes nowhere and a plain {store}/cart link would
    open an EMPTY cart.

    Instead the channel layer keeps the shopper's lines (variant id + quantity)
    in the conversation's context_data and hands them to Shopify in a cart
    permalink when the shopper taps "View cart" / "Checkout":

        {store}/cart/{variant}:{qty},...                    -> checkout
        {store}/cart/{variant}:{qty},...?storefront=true    -> cart page

    No Shopify cart is created server-side; the store builds it when the link
    is opened. Pure functions only: no Flask, no DB, no import of
    channels.common (common imports this module).

    Opening the same link twice in one browser adds the items twice (Shopify
    permalinks add to the existing cart). Accepted; noted in the plan.

WOOCOMMERCE (plugin 1.0.18+, tenants.features["channel_cart"])
    WooCommerce has no link that adds several items, so the plugin answers
    one (MiraQ_Channel_Cart):

        {site}/?miraq_cart=<items>&to=checkout|cart&r=<random>

    <items> is base64url JSON: [[product_id, variation_id, qty, {attr: value}], …].
    The plugin checks every line (published, purchasable, in stock, the
    variation belongs to the product), adds what it can to the shopper's
    WooCommerce cart the way "Order again" does, and opens checkout or the
    cart. `r` makes a reload open the cart instead of adding again. The link
    carries only product IDs, like WooCommerce's own ?add-to-cart= links.
    Lines are kept from ADD_TO_CART actions; a reorder builds its own link
    (handlers/order_handler.py).
"""

import base64
import json
import secrets
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import quote, urlencode

CART_CONTEXT_KEY = "channel_cart"
ADD_ACTION       = "SHOPIFY_ADD_TO_CART"
CART_ACTIONS     = frozenset({"OPEN_CART_PANEL", "OPEN_CHECKOUT_PANEL"})
WOO_ADD_ACTION   = "ADD_TO_CART"
ADD_ACTIONS      = frozenset({ADD_ACTION, WOO_ADD_ACTION})
WOO_CART_QUERY   = "miraq_cart"
# WooCommerce lines carry options, so fewer fit under the 2000-char limit.
WOO_MAX_LINES    = 20
WOO_MAX_URL      = 1900

# A permalink must stay well under Instagram's 2000-char web_url limit.
MAX_LINES = 50
MAX_QTY   = 999
_SUMMARY_LINES = 5

EMPTY_CART_TEXT = "Your cart is empty. Tell me what you'd like to add and I'll put it in."
CHECKOUT_TEXT   = "Tap below to review your order and pay on the store's secure checkout."
CART_FULL_TEXT  = "Your cart is full ({max} different items), so I couldn't add: {names}."
CART_TOO_LONG_TEXT = ("Your cart has too many different items to open from this chat. "
                      "Please finish on the store's website.")


@dataclass
class ChannelCart:
    lines: List[dict] = field(default_factory=list)     # [{"v": "123", "q": 2, "n": "Name"}]
    rejected: List[str] = field(default_factory=list)   # names that did not fit this turn


def normalize(raw) -> List[dict]:
    """Clean lines read back from context_data; anything malformed is dropped."""
    lines = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        v = str(item.get("v") or "").strip()
        try:
            q = int(item.get("q"))
        except (TypeError, ValueError):
            continue
        if v.isdigit() and q >= 1:
            lines.append({"v": v, "q": min(q, MAX_QTY), "n": str(item.get("n") or "")[:120]})
    return lines[:MAX_LINES]


def add_lines(lines: List[dict], actions) -> Tuple[bool, List[str]]:
    """
    Merge SHOPIFY_ADD_TO_CART actions into `lines` (in place).
    Returns (changed, rejected_names). An add that cannot be recorded is
    reported rather than dropped silently.
    """
    changed, rejected = False, []
    for action in actions or []:
        if (action or {}).get("type") != ADD_ACTION:
            continue
        payload = action.get("payload") or {}
        variant = str(payload.get("variant_numeric_id") or "").strip()
        name = str(payload.get("name") or "").strip()
        if not variant.isdigit():
            rejected.append(name or "an item")
            continue
        try:
            qty = max(1, int(payload.get("quantity") or 1))
        except (TypeError, ValueError):
            qty = 1
        existing = next((l for l in lines if l["v"] == variant), None)
        if existing:
            existing["q"] = min(existing["q"] + qty, MAX_QTY)
        elif len(lines) < MAX_LINES:
            lines.append({"v": variant, "q": min(qty, MAX_QTY), "n": name[:120]})
        else:
            rejected.append(name or "an item")
            continue
        changed = True
    return changed, rejected


def cart_url(store_url: str, lines: List[dict], *, checkout: bool,
             session_id: Optional[str] = None) -> str:
    """Cart permalink. "" when there is nothing to open."""
    if not store_url or not lines:
        return ""
    path = ",".join(f"{l['v']}:{l['q']}" for l in lines)
    params = [] if checkout else ["storefront=true"]
    if session_id:
        # Becomes an order note attribute; /events/order-paid uses it to post
        # "order placed" back into this chat (same as the reorder link).
        params.append("attributes%5Bmiraq_session_id%5D=" + quote(str(session_id)))
    url = f"{store_url.rstrip('/')}/cart/{path}"
    return url + ("?" + "&".join(params) if params else "")


# ── WooCommerce ──────────────────────────────────────────────────────────────

def woo_cart_base(tenant) -> str:
    """The store's site URL when its plugin builds carts from chat links
    (features["channel_cart"], reported by plugin 1.0.18+); "" otherwise."""
    if tenant is None or (getattr(tenant, "ecommerce_backend", "") or "") != "woocommerce":
        return ""
    if not (getattr(tenant, "features", None) or {}).get("channel_cart"):
        return ""
    return str(getattr(tenant, "wp_base_url", "") or "").strip().rstrip("/")


def _woo_attrs(raw) -> dict:
    """{attribute: value} from a Store API variation list or a saved dict."""
    out = {}
    if isinstance(raw, dict):
        items = raw.items()
    elif isinstance(raw, list):
        items = ((i.get("attribute"), i.get("value")) for i in raw if isinstance(i, dict))
    else:
        return out
    for k, v in items:
        k, v = str(k or "").strip(), str(v or "").strip()
        if k and v:
            out[k[:100]] = v[:200]
    return out


def normalize_woo(raw) -> List[dict]:
    """WooCommerce lines read back from context_data: [{"p", "v", "q", "a", "n"}]."""
    lines = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        p, v = str(item.get("p") or "").strip(), str(item.get("v") or "0").strip()
        try:
            q = int(item.get("q"))
        except (TypeError, ValueError):
            continue
        if p.isdigit() and v.isdigit() and q >= 1:
            lines.append({"p": p, "v": v, "q": min(q, MAX_QTY), "a": _woo_attrs(item.get("a")),
                          "n": str(item.get("n") or "")[:120]})
    return lines[:WOO_MAX_LINES]


def add_woo_lines(lines: List[dict], actions) -> Tuple[bool, List[str]]:
    """add_lines() for WooCommerce ADD_TO_CART actions (product + variation + options)."""
    changed, rejected = False, []
    for action in actions or []:
        if (action or {}).get("type") != WOO_ADD_ACTION:
            continue
        payload = action.get("payload") or {}
        p = str(payload.get("product_id") or "").strip()
        v = str(payload.get("variation_id") or "0").strip()
        name = str(payload.get("name") or "").strip()
        if not p.isdigit() or not v.isdigit():
            rejected.append(name or "an item")
            continue
        try:
            qty = max(1, int(payload.get("quantity") or 1))
        except (TypeError, ValueError):
            qty = 1
        attrs = _woo_attrs(payload.get("variation"))
        existing = next((l for l in lines if l["p"] == p and l["v"] == v and l["a"] == attrs), None)
        if existing:
            existing["q"] = min(existing["q"] + qty, MAX_QTY)
        elif len(lines) < WOO_MAX_LINES:
            lines.append({"p": p, "v": v, "q": min(qty, MAX_QTY), "a": attrs, "n": name[:120]})
        else:
            rejected.append(name or "an item")
            continue
        changed = True
    return changed, rejected


def woo_cart_url(site_url: str, lines: List[dict], *, checkout: bool) -> str:
    """The plugin's cart link for these lines. "" when there is nothing to open
    or the link would be too long for Instagram."""
    if not site_url or not lines:
        return ""
    items = [[int(l["p"]), int(l["v"] or 0), int(l["q"])] + ([l["a"]] if l.get("a") else [])
             for l in lines]
    packed = base64.urlsafe_b64encode(
        json.dumps(items, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")
    url = f"{site_url.rstrip('/')}/?" + urlencode({
        WOO_CART_QUERY: packed,
        "to": "checkout" if checkout else "cart",
        "r": secrets.token_urlsafe(8),
    })
    return url if len(url) <= WOO_MAX_URL else ""


def channel_cart_url(platform: str, store_url: str, lines: List[dict], *, checkout: bool,
                     session_id: Optional[str] = None) -> str:
    """The cart button's link for this store's platform."""
    if platform == "woocommerce":
        return woo_cart_url(store_url, lines, checkout=checkout)
    return cart_url(store_url, lines, checkout=checkout, session_id=session_id)


def _line_text(l: dict) -> str:
    return f"• {l['n'] or 'Item'} ×{l['q']}"


def cart_summary(lines: List[dict]) -> str:
    out = [_line_text(l) for l in lines[:_SUMMARY_LINES]]
    if len(lines) > _SUMMARY_LINES:
        out.append(f"…and {len(lines) - _SUMMARY_LINES} more")
    return "\n".join(out)


def added_text(actions) -> str:
    """What the shopper is told after an add (replaces 'Adding … to your cart…')."""
    parts = []
    for a in actions or []:
        if (a or {}).get("type") not in ADD_ACTIONS:
            continue
        p = a.get("payload") or {}
        parts.append(f"{p.get('name') or 'Item'} ×{p.get('quantity') or 1}")
    if not parts:
        return ""
    return ("Added to your cart: " + ", ".join(parts) +
            ".\nSay \"view cart\" or \"checkout\" when you're ready.")