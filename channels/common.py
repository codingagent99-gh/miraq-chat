"""
Channel-neutral pieces shared by the WhatsApp and Instagram renderers.

The widget response is rich (cards, chips, typed actions). Messaging channels
are not, so this module reduces a turn to a small neutral shape — text,
product cards, reply options, link buttons — and each channel renderer only
decides how to lay that shape out within its own limits.

REPLY IDS
---------
Button/list/quick-reply titles are truncated to fit the channel (WhatsApp
buttons allow 20 chars), so the title cannot be sent back as the message.
The full intent rides in the id/payload instead, and routes/channel.py
decodes it:

    s:<text>     a suggestion chip  -> message = <text>
                 (catalog entries too: s:<category_request(name, kind)>)
    c:<name>     a category (older replies) -> message = category_request(name)
    p:<page>     "Show more"        -> re-run the last user query at <page>
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple

from app_config import get_currency_symbol
from channels import cart as cart_mod
from reply_texts import get_message, reply_text

SUPPORTED_CHANNELS = frozenset({"whatsapp", "instagram"})

# Catalog names written into the message text, like the widget's tile grid:
# the reply options can't hold them all (Instagram 13, WhatsApp 10). Every
# name is listed; the names are wrapped into lines of at most this many
# characters, between entries, so a channel that splits long text (Instagram,
# 1000 per message) never cuts a name in half.
CATALOG_LINE = 300

SHOW_MORE_TITLE = "Show more"

# Max id/payload length we emit. WhatsApp list rows cap at 200, buttons at 256,
# Instagram payloads at 1000 — 200 is safe everywhere.
_MAX_REPLY_ID = 200

# Actions that only make sense inside the widget (bulk flow, cart buttons
# wired to widget-side handlers). Dropped silently on channels.
WIDGET_ONLY_ACTIONS = frozenset({
    "SHOW_BULK_ORDER_BUTTON",
    "SHOW_BULK_VARIANT_PROMPT",
    "PROPOSE_CHECKOUT_ADDRESS",
})

MAX_ORDER_LINES = 5
# Items listed per order in an order list; the rest show as "…and N more".
# "show me order #N" (the order's own option) lists them all.
MAX_ORDER_ITEMS = 6
# What tapping an order card in the widget sends (ChatWidget onOrderClick);
# each listed order gets a reply option that sends the same.
ORDER_DETAIL_QUERY = "show me order #{number}"


# ── Neutral turn shape ────────────────────────────────────────────────────────

@dataclass
class ReplyOption:
    id: str
    title: str        # full, untruncated label; renderers truncate


@dataclass
class LinkButton:
    label: str
    url: str
    short_label: str = ""     # for buttons with tight limits (WhatsApp: 20)


@dataclass
class ProductCard:
    name: str
    price_line: str
    image: str
    url: str


@dataclass
class OrderCard:
    """A listed order as a tappable card that opens it in the customer's account."""
    title: str
    subtitle: str
    url: str


@dataclass
class ChannelTurn:
    text: str                                   # markdown, as the widget gets it
    products: List[ProductCard] = field(default_factory=list)
    suggestions: List[ReplyOption] = field(default_factory=list)
    categories: List[ReplyOption] = field(default_factory=list)
    links: List[LinkButton] = field(default_factory=list)
    order_cards: List[OrderCard] = field(default_factory=list)

    @property
    def options(self) -> List[ReplyOption]:
        return self.suggestions + self.categories


# ── Reply-id codec ────────────────────────────────────────────────────────────

def encode_reply_id(kind: str, value) -> str:
    return f"{kind}:{value}"[:_MAX_REPLY_ID]


def decode_reply_id(reply_id: str) -> Tuple[Optional[str], Optional[int]]:
    """
    Returns (message, page). page is set only for "Show more", in which case
    message is None and the caller re-runs the previous query.
    Unknown ids return (None, None) so the caller can fall back to the text.
    """
    kind, sep, value = (reply_id or "").partition(":")
    if not sep or not value:
        return None, None
    if kind == "s":
        return value, None
    if kind == "c":
        return category_request(value), None
    if kind == "p" and value.isdigit():
        return None, int(value)
    return None, None


def category_request(name: str, kind: str = "category") -> str:
    """What tapping a catalog tile sends in the widget (MessageRow.tsx
    categoryRequest) — keep the two in step. The word "category" or "tag" next
    to the name is the backend's signal for which one is meant: "Sale category"
    is the Sale collection, while "Show me Sale" read as every product on sale."""
    name = (name or "").strip()
    if kind == "tag":
        return name if re.search(r"\b(?:tags?|tagged)\s*$", name, re.I) else f"{name} tag"
    if re.search(r"\b(?:categor(?:y|ies)|collections?)\s*$", name, re.I):
        return name
    return f"{name} category"


# ── Text helpers ──────────────────────────────────────────────────────────────

def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_LINK_RE      = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD_RE      = re.compile(r"\*\*(.+?)\*\*", re.S)
_HEADING_RE   = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.M)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BR_RE        = re.compile(r"<br\s*/?>", re.I)
_TAG_RE       = re.compile(r"</?[a-zA-Z][^>]*>")
_BULLET_RE    = re.compile(r"^(\s*)[-*]\s+", re.M)


def _link_repl(m: "re.Match") -> str:
    label, url = m.group(1).strip(), m.group(2)
    return url if label == url else f"{label}: {url}"


def _flatten_tables(text: str) -> str:
    out = []
    for line in text.split("\n"):
        if _TABLE_SEP_RE.match(line) and "-" in line:
            continue
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            line = " · ".join(c for c in cells if c)
        out.append(line)
    return "\n".join(out)


def _common_cleanup(text: str) -> str:
    text = (text or "").replace("\r\n", "\n")
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = text.replace("&amp;", "&")
    text = _flatten_tables(text)
    text = _LINK_RE.sub(_link_repl, text)
    text = _BULLET_RE.sub(r"\1• ", text)
    return text


def _collapse_blank_lines(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def markdown_to_whatsapp(text: str) -> str:
    """WhatsApp: *bold*, _italic_, ~strike~. Links render as bare URLs."""
    text = _common_cleanup(text)
    text = _HEADING_RE.sub(lambda m: f"*{m.group(1).strip('*')}*", text)
    text = _BOLD_RE.sub(lambda m: f"*{m.group(1)}*", text)
    return _collapse_blank_lines(text)


def markdown_to_plain(text: str) -> str:
    """Instagram renders no formatting at all."""
    text = _common_cleanup(text)
    text = _HEADING_RE.sub(lambda m: m.group(1), text)
    text = _BOLD_RE.sub(lambda m: m.group(1), text)
    return _collapse_blank_lines(text)


def split_text(text: str, limit: int) -> List[str]:
    """Split on paragraph, then line, then hard boundaries; never exceeds limit."""
    text = (text or "").strip()
    if not text:
        return []
    chunks, current = [], ""

    def _pieces(block: str):
        if len(block) <= limit:
            yield block
            return
        for line in block.split("\n"):
            while len(line) > limit:
                cut = line.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                yield line[:cut]
                line = line[cut:].lstrip()
            yield line

    for para in text.split("\n\n"):
        for i, piece in enumerate(_pieces(para)):
            sep = "\n\n" if i == 0 else "\n"
            candidate = f"{current}{sep}{piece}" if current else piece
            if len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = piece
    if current:
        chunks.append(current)
    return [c.strip() for c in chunks if c.strip()]


# ── Response -> ChannelTurn ───────────────────────────────────────────────────

def _money(value, symbol: str) -> str:
    try:
        return f"{symbol}{float(value):,.2f}"
    except (TypeError, ValueError):
        return ""


def _product_card(p: dict, symbol: str) -> Optional[ProductCard]:
    name = (p.get("name") or "").replace("&amp;", "&").strip()
    if not name:
        return None
    # No price shown for a product the store won't sell: in WooCommerce that
    # means it has no price, which would otherwise read as "$0.00".
    price = _money(p.get("price"), symbol) if p.get("purchasable") is not False else ""
    if p.get("on_sale") and p.get("regular_price") and price:
        regular = _money(p.get("regular_price"), symbol)
        if regular and regular != price:
            price = f"{price} (was {regular})"
    # Stock and purchasability are separate (formatters._stock_flags): an
    # unpriced product is in stock but can't be ordered.
    if p.get("in_stock") is False:
        stock = "Out of stock"
    elif p.get("purchasable") is False:
        stock = "Not available to buy"
    else:
        stock = "In stock"
    price_line = " · ".join(x for x in (price, stock) if x)
    images = p.get("images") or []
    first = images[0] if images else ""
    # Variation cards fall back to the parent's RAW images, which on Shopify
    # are dicts ({"src": ...}), not URL strings (formatters.format_variation).
    if isinstance(first, dict):
        first = first.get("src") or first.get("url") or ""
    image = first if isinstance(first, str) else ""
    return ProductCard(
        name=name,
        price_line=price_line,
        image=image if image.startswith("https://") else "",
        url=p.get("permalink") or "",
    )


def _catalog_text(categories: list) -> str:
    """Every catalog name with its item count, categories then tags, like the
    widget's tiles: "Floor – 14 · Sale – 8". The count follows a dash, not in
    brackets: "(8)" ends in "8)", which can be shown as the 😎 emoticon."""
    groups = {"category": [], "tag": []}
    for c in categories:
        name = (c.get("name") or "").replace("&amp;", "&").strip()
        if not name:
            continue
        try:
            count = int(c.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        groups["tag" if c.get("type") == "tag" else "category"].append(
            f"{name} – {count}" if count > 0 else name)

    def wrap(names) -> str:
        lines, line = [], ""
        for n in names:
            candidate = f"{line} · {n}" if line else n
            if line and len(candidate) > CATALOG_LINE:
                lines.append(line + " ·")
                line = n
            else:
                line = candidate
        lines.append(line)
        return "\n".join(lines)

    blocks = [(header, wrap(groups[kind]))
              for kind, header in (("category", "Categories"), ("tag", "Tags")) if groups[kind]]
    if not blocks:
        return ""
    text = blocks[0][1] if len(blocks) == 1 else "\n\n".join(f"{h}\n{body}" for h, body in blocks)
    return text + ('\n\n' + reply_text("channel.catalog_pick"))


def _order_number(o: dict) -> str:
    return str(o.get("order_number") or o.get("id") or "")


def _order_card(o: dict, order_url_base: str, symbol: str) -> Optional[OrderCard]:
    """
    The order's card: "Order 1352" / "Pending – ₹417.20", opening
    order_url_base + the order's numeric ID. None when the ID isn't a Shopify
    order ID. The subtitle uses "–", not "·": the webhook service reads the text
    before a "·" in a card's subtitle as a product price and drops the rest.
    """
    order_id = str(o.get("id") or "").rsplit("/", 1)[-1]
    if not order_id.isdigit():
        return None
    number = str(o.get("order_number") or "").strip()
    status = str(o.get("status") or "").replace("-", " ").title()
    try:
        total = _money(o.get("total"), o.get("currency") or symbol) if float(o.get("total") or 0) > 0 else ""
    except (TypeError, ValueError):
        total = ""
    return OrderCard(
        title=f"Order {number}" if number else "Your order",
        subtitle=" – ".join(x for x in [status, total] if x),
        url=order_url_base + order_id,
    )


def _order_date(value) -> str:
    raw = str(value or "")
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:10]
    return f"{d:%b} {d.day}, {d.year}"


def _order_place(shipping) -> str:
    # The same line as the widget's order card (OrderListCards.tsx): Shopify
    # orders carry only town, region and country.
    s = shipping if isinstance(shipping, dict) else {}
    if not (s.get("address_1") or s.get("city")):
        return ""
    name = " ".join(str(x) for x in (s.get("first_name"), s.get("last_name")) if x)
    parts = [name, s.get("address_1"), s.get("city"), s.get("state"), s.get("postcode"),
             "" if s.get("address_1") else s.get("country")]
    return ", ".join(str(x) for x in parts if x)


def _order_lines(orders: list, symbol: str) -> str:
    """One block per order, laid out like the widget's order cards."""
    blocks = []
    for o in orders[:MAX_ORDER_LINES]:
        status = str(o.get("status") or "").replace("-", " ").title()
        lines = [" · ".join(x for x in [f"**Order #{_order_number(o)}**", status] if x)]
        date = _order_date(o.get("date_created"))
        if date:
            lines.append(date)
        items = o.get("items") or []
        for it in items[:MAX_ORDER_ITEMS]:
            line = f"• {it.get('name') or 'Item'} × {it.get('quantity') or 1}"
            attrs = " · ".join(str(a.get("value")) for a in it.get("variation_attributes") or []
                               if isinstance(a, dict) and a.get("value"))
            lines.append(f"{line} ({attrs})" if attrs else line)
        if len(items) > MAX_ORDER_ITEMS:
            lines.append(f"…and {len(items) - MAX_ORDER_ITEMS} more")
        place = _order_place(o.get("shipping"))
        if place:
            lines.append(f"Ships to: {place}")
        count = o.get("item_count")
        count = len(items) if count is None else count
        try:
            total = _money(o.get("total"), o.get("currency") or symbol) if float(o.get("total") or 0) > 0 else ""
        except (TypeError, ValueError):
            total = ""
        lines.append(" · ".join(x for x in [f"{count} item{'' if count == 1 else 's'}", total] if x))
        blocks.append("\n".join(lines))
    if len(orders) > MAX_ORDER_LINES:
        blocks.append(f"…and {len(orders) - MAX_ORDER_LINES} more")
    return "\n\n".join(blocks)


def _top_sellers_text(payload: dict) -> str:
    blocks = []
    label = payload.get("window_label") or ""
    for g in payload.get("groups") or []:
        names = [(p.get("name") or "").strip() for p in g.get("products") or []]
        names = [n for n in names if n][:3]
        if names:
            blocks.append(f"**{g.get('name')}**\n" + "\n".join(f"- {n}" for n in names))
    if not blocks:
        return ""
    head = reply_text("channel.best_sellers_period", period=label) if label else reply_text("channel.best_sellers")
    return head + "\n\n" + "\n\n".join(blocks)


_CHANNEL_NAMES = {"whatsapp": "WhatsApp", "instagram": "Instagram"}


def _short_channel_label(channel) -> str:
    name = _CHANNEL_NAMES.get(str(channel or "").lower())
    return f"Chat on {name}" if name else "Chat with us"


def _without_checkout_link(line: str, url: str) -> str:
    """A reorder message's line for a chat where the checkout link is a button."""
    default = next(l for l in get_message("reorder.ready_link").default.split("\n") if "{checkout_url}" in l)
    link = re.compile(r"\[([^\]]+)\]\(" + re.escape(url) + r"\)")
    alone = not link.sub("", line).replace(url, "").strip()
    if alone or line.strip() == default.replace("{checkout_url}", url).strip():
        return reply_text("cart.checkout_channel")
    return link.sub(r"\1", line).replace(url, "").rstrip()


def build_turn(data: dict, max_products: int, store_url: str = "",
               cart: Optional["cart_mod.ChannelCart"] = None,
               session_id: str = "", order_url_base: str = "",
               platform: str = "shopify") -> ChannelTurn:
    """
    store_url + cart switch on the cart buttons (channels/cart.py): Shopify
    cart permalinks, or for WooCommerce (platform="woocommerce") the plugin's
    cart link. Either missing (cart state unavailable, a WooCommerce plugin
    without cart links) leaves cart actions ignored, exactly as before.

    order_url_base ("https://shopify.com/<shop id>/account/orders/") adds a
    View order card per listed order; empty leaves orders as text only.
    """
    symbol = get_currency_symbol()
    extra_text: List[str] = []
    suggestion_texts: List[str] = list(data.get("suggestions") or [])
    links: List[LinkButton] = []

    if data.get("orders"):
        extra_text.append(_order_lines(data["orders"], symbol))
    if data.get("categories"):
        extra_text.append(_catalog_text(data["categories"]))

    for action in data.get("actions") or []:
        a_type = (action or {}).get("type")
        payload = (action or {}).get("payload") or {}
        if a_type in WIDGET_ONLY_ACTIONS:
            continue
        if a_type == "SHOW_SIGN_IN" and payload.get("url"):
            # One-time customer sign-in (channel_link.py): a real link button.
            links.append(LinkButton(
                label=payload.get("label") or "Sign in to your account",
                url=payload["url"],
                short_label="Sign in",
            ))
        elif a_type == "SHOW_HUMAN_HANDOFF" and payload.get("url"):
            links.append(LinkButton(
                label=payload.get("label") or "Chat with us",
                url=payload["url"],
                short_label=_short_channel_label(payload.get("channel")),
            ))
        elif a_type == "SHOW_TOP_SELLERS_BY_COLLECTION":
            block = _top_sellers_text(payload)
            if block:
                extra_text.append(block)

    bot_message = data.get("bot_message") or ""

    # Document answers (handlers/document_handler.py): the "Read more" link
    # becomes a button and its line is dropped from the text (removing only
    # the link would leave the label hanging). The quote itself is unchanged.
    doc_btn = ((data.get("metadata") or {}).get("document") or {}).get("button") or {}
    if data.get("intent") == "document_question" and doc_btn.get("url"):
        links.append(LinkButton(label=doc_btn.get("label") or "Read more", url=doc_btn["url"],
                                short_label=doc_btn.get("short") or "Read more"))
        bot_message = "\n".join(l for l in bot_message.split("\n") if doc_btn["url"] not in l)
        bot_message = re.sub(r"\n{3,}", "\n\n", bot_message).strip()

    # Reorder (handlers/order_handler.py; Shopify, or WooCommerce through the
    # plugin's cart link): the checkout link becomes the
    # same "Review and pay at checkout" button as a cart checkout, and its line
    # becomes the cart's checkout sentence ("Tap below to review …") — removing
    # only the link would leave "to review your order…" hanging. A line the
    # store worded itself can hold more, such as the items: only its link goes.
    reorder_url = str((data.get("metadata") or {}).get("checkout_url") or "").strip()
    if reorder_url:
        links.append(LinkButton(label="Review and pay at checkout", url=reorder_url,
                                short_label="Checkout"))
        bot_message = "\n".join(_without_checkout_link(l, reorder_url) if reorder_url in l else l
                                for l in bot_message.split("\n"))

    action_types = {(a or {}).get("type") for a in data.get("actions") or []}

    if store_url and cart is not None:
        if action_types & cart_mod.CART_ACTIONS:
            # Both "view cart" and "checkout" arrive as OPEN_CART_PANEL; the
            # intent tells them apart (the widget needs them identical).
            checkout = data.get("intent") == "checkout" or "OPEN_CHECKOUT_PANEL" in action_types
            url = cart_mod.channel_cart_url(platform, store_url, cart.lines, checkout=checkout,
                                            session_id=session_id)
            if url:
                label, short = (("Review and pay at checkout", "Checkout") if checkout
                                else ("Open your cart", "View cart"))
                links.append(LinkButton(label=label, url=url, short_label=short))
                bot_message = (reply_text("cart.checkout_channel") if checkout else
                               "Your cart:\n" + cart_mod.cart_summary(cart.lines) +
                               ('\n\n' + reply_text("channel.open_link")))
            elif cart.lines:
                bot_message = reply_text("cart.too_long_channel")
            else:
                bot_message = reply_text("cart.empty_channel")
            # "Clear cart" edits a browser cart this chat does not have.
            suggestion_texts = [s for s in suggestion_texts if str(s).strip().lower() != "clear cart"]
        elif action_types & cart_mod.ADD_ACTIONS:
            # The add itself happens when the shopper opens the cart link.
            bot_message = cart_mod.added_text(data.get("actions")) or bot_message
            if cart.rejected:
                bot_message += "\n" + reply_text(
                    "cart.full_channel",
                    max=cart_mod.WOO_MAX_LINES if platform == "woocommerce" else cart_mod.MAX_LINES,
                    items=", ".join(cart.rejected))

    text = "\n\n".join(x for x in [bot_message] + extra_text if x)
    # A link that is also sent as a button would show twice; keep the button.
    button_urls = {l.url for l in links}
    if button_urls:
        text = _LINK_RE.sub(lambda m: "" if m.group(2) in button_urls else m.group(0), text)

    products = [c for c in (_product_card(p, symbol) for p in data.get("products") or []) if c]

    order_cards = []
    if order_url_base:
        order_cards = [c for c in (_order_card(o, order_url_base, symbol)
                                   for o in (data.get("orders") or [])[:MAX_ORDER_LINES]) if c]

    seen = set()
    suggestions = []
    for s in suggestion_texts:
        s = str(s or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            suggestions.append(ReplyOption(encode_reply_id("s", s), s))

    pagination = data.get("pagination") or data.get("order_pagination") or {}
    if pagination.get("has_more"):
        next_page = int(pagination.get("page") or 1) + 1
        suggestions.insert(0, ReplyOption(encode_reply_id("p", next_page), SHOW_MORE_TITLE))

    # One option per listed order, first, like the widget's tappable cards.
    order_options = []
    for o in (data.get("orders") or [])[:MAX_ORDER_LINES]:
        number = _order_number(o)
        title = f"Order #{number}"
        if number and title.lower() not in seen:
            seen.add(title.lower())
            order_options.append(ReplyOption(
                encode_reply_id("s", ORDER_DETAIL_QUERY.format(number=number)), title))
    suggestions = order_options + suggestions

    categories = []
    for c in data.get("categories") or []:
        name = (c.get("name") or "").replace("&amp;", "&").strip()
        if name:
            kind = "tag" if c.get("type") == "tag" else "category"
            categories.append(ReplyOption(encode_reply_id("s", category_request(name, kind)), name))

    return ChannelTurn(
        text=text,
        products=products[:max_products],
        suggestions=suggestions,
        categories=categories,
        links=links,
        order_cards=order_cards,
    )