"""
Editable bot replies.

Every fixed sentence the chat sends a shopper is listed here once, with its
default text (the wording the code has always used). Handlers ask for a
message by key:

    reply_text("order.placed", order_number=order_id)

and get the store's own wording if its admin edited that message, otherwise
the default. Edited texts are stored per store on the control-plane row as
tenants.features["replies"] = {key: text}, holding only the messages the
store changed. Who changed each message last, and when, is kept beside it in
tenants.features["replies_meta"] = {key: {"by", "at", "via"}} ("at" in UTC;
"via" is "shopify", "wordpress" or "whatsapp"), for the admin pages and the
reply text file. Edits made before that was kept have no entry.

Rules for an edited text (validate()):
  - it keeps the placeholders the message can't work without (REQUIRED);
  - it uses no placeholder the default doesn't have;
  - at most MAX_LENGTH characters;
  - an empty text, or one equal to the default, resets the message.

The default's other placeholders are recommended: an edit that drops one can
be saved, after the admin has seen a notice about it (notices()).

At send time a saved text that can't be filled (for example a placeholder was
renamed in a later code change) falls back to the default and is logged.

Not covered: button labels, AI-written text, product/order/cart blocks built
from store data, and the browser sign-in pages.
"""

import string
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

FEATURE_KEY = "replies"
META_KEY = "replies_meta"
VIA = ("shopify", "wordpress", "whatsapp")
MAX_LENGTH = 1000  # Instagram's limit for one message

# Where a message can show. "channels" = Instagram and WhatsApp.
WHERE_LABELS = {
    "all": "Website, Instagram and WhatsApp",
    "website": "Website",
    "channels": "Instagram and WhatsApp",
    "whatsapp": "WhatsApp",
}


@dataclass(frozen=True)
class Message:
    key: str
    group: str
    label: str
    where: str
    default: str
    # The Instagram/WhatsApp version of this message, picked instead of it
    # when the shopper is on a channel (the order lists: "Pick one below").
    channel_key: Optional[str] = None

    @property
    def placeholders(self) -> list:
        return placeholders_of(self.default)


_MESSAGES: dict = {}


def _m(key, group, label, where, default, channel_key=None):
    _MESSAGES[key] = Message(key, group, label, where, default, channel_key)


# ── Placeholders ─────────────────────────────────────────────────────────────

class TemplateError(ValueError):
    pass


def _parse(text: str) -> list:
    """[(literal, name or None)], or TemplateError. Only plain {name} fields:
    no attributes, indexes, format specs or conversions."""
    try:
        parts = list(string.Formatter().parse(text))
    except ValueError as e:
        raise TemplateError("Check the curly brackets: each placeholder is written as {name}.") from e
    out = []
    for literal, field, spec, conv in parts:
        if field is not None and (not field.isidentifier() or spec or conv):
            raise TemplateError(f"{{{field}}} is not a placeholder this message has.")
        out.append((literal, field))
    return out


def placeholders_of(text: str) -> list:
    seen = []
    for _, field in _parse(text):
        if field and field not in seen:
            seen.append(field)
    return seen


def _fill(text: str, values: dict) -> str:
    out = []
    for literal, field in _parse(text):
        out.append(literal)
        if field is not None:
            out.append(str(values[field]))
    return "".join(out)


# ── Reading ──────────────────────────────────────────────────────────────────

def _current_features() -> dict:
    try:
        from store_registry import get_tenant_features
        return get_tenant_features() or {}
    except Exception:
        return {}


def _on_channel() -> bool:
    try:
        from identity import current_identity
        return current_identity().source == "channel"
    except Exception:
        return False


def overrides_from(features: Optional[dict]) -> dict:
    """The store's edited texts that still belong to a known message."""
    raw = (features or {}).get(FEATURE_KEY)
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in _MESSAGES and isinstance(v, str) and v.strip()}


def editor(name, via: str) -> dict:
    """Who is saving: the person's name (may be empty) and where from (VIA)."""
    return {"by": " ".join(str(name or "").split())[:80], "via": via if via in VIA else ""}


def meta_from(features: Optional[dict]) -> dict:
    """{key: {"by", "at", "via"}} for messages with a recorded last edit."""
    raw = (features or {}).get(META_KEY)
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items()
            if k in _MESSAGES and isinstance(v, dict) and isinstance(v.get("at"), str)}


def edit_info(entry: Optional[dict], features: Optional[dict]) -> Optional[dict]:
    """A last-edit entry as the admin pages and the file show it:
    {"by", "via", "on"} with "on" in the store's time zone."""
    if not entry:
        return None
    import store_timezone
    on = store_timezone.format_time(entry.get("at"), features)
    if not on:
        return None
    return {"by": str(entry.get("by") or ""), "via": str(entry.get("via") or ""), "on": on}


def edited_by_label(info: Optional[dict]) -> str:
    """"Diya", "Diya (WhatsApp)", "WhatsApp" or "" for the file's "Edited by"."""
    if not info:
        return ""
    by = info.get("by") or ""
    if info.get("via") == "whatsapp":
        return f"{by} (WhatsApp)" if by else "WhatsApp"
    return by


def last_edit(features: Optional[dict]) -> Optional[dict]:
    """The store's most recent reply text edit, as edit_info shows it."""
    entries = list(meta_from(features).values())
    if not entries:
        return None
    return edit_info(max(entries, key=lambda e: e["at"]), features)


def reply_text(key: str, **values) -> str:
    """The text for message `key`, in this store's wording, with `values`
    filled into its placeholders."""
    msg = _MESSAGES[key]
    if msg.channel_key and _on_channel():
        msg = _MESSAGES[msg.channel_key]
    edited = overrides_from(_current_features()).get(msg.key)
    if edited is not None:
        try:
            return _fill(edited, values)
        except (TemplateError, KeyError) as e:
            logger.warning("reply %s: saved text can't be filled (%s); using the default", msg.key, e)
    return _fill(msg.default, values)


def get_message(key: str) -> Optional[Message]:
    return _MESSAGES.get(key)


def all_messages() -> list:
    return list(_MESSAGES.values())


def groups() -> list:
    """Group names in list order."""
    seen = []
    for m in _MESSAGES.values():
        if m.group not in seen:
            seen.append(m.group)
    return seen


def admin_payload(features: Optional[dict]) -> dict:
    """What the admin pages (Shopify app, WordPress plugin) load and get back
    after a save."""
    return {
        "groups": groups(),
        "messages": catalog(features),
        "where_labels": WHERE_LABELS,
        "max_length": MAX_LENGTH,
        "last_edit": last_edit(features),
        "guide_heading": GUIDE_HEADING,
    }


# ── Guidance for placeholders ──────────────────────────────────────────────
# What each placeholder is filled in with, shown under each message on the
# admin pages and in the reply text file, so an admin knows what to keep and
# how to write around it. (meaning, example); example may be "".

PLACEHOLDER_GUIDE = {
    "account_url": ("the link to the shopper's account page", ""),
    "action": ("USE or EXCLUDE, whichever the chat thinks the shopper meant", ""),
    "address": ("the address the shopper typed", "12 MG Road, Pune"),
    "address_url": ("the link to the shopper's address page", ""),
    "as_email": ("\" as\" and the shopper's email, or nothing. Put it straight after \"signed in\"", ""),
    "bot_name": ("the chat assistant's name", ""),
    "categories": ("the categories the product is in", "Wall Tiles"),
    "category": ("a category name", "Floor Tiles"),
    "channel": ("Instagram or WhatsApp", ""),
    "checkout_url": ("the checkout link. Keep it inside the link brackets, as in [text]({checkout_url})", ""),
    "corrected": ("the corrected spelling", "marble"),
    "corrections": ("the words that were corrected, and what they were changed to", ""),
    "count": ("a number", "12"),
    "currency": ("the currency symbol. Keep it right before the amount", "₹"),
    "current_filters": ("the filters already in use", "Colour: White"),
    "current_value": ("the option the shopper is already looking at", "Matte"),
    "customer": ("the customer this order line is for", "Asha"),
    "email": ("the shopper's email", "asha@example.com"),
    "filter": ("the filter searched for", "white marble"),
    "filters": ("the filters the shopper chose", "Colour: White, Finish: Matte"),
    "first": ("the number of the first topic shown", "1"),
    "for_handle": ("\" for \" and the shopper's Instagram name, or nothing. Put it straight after \"team\"", ""),
    "is_are": ("\"is\" for one, \"are\" for more", ""),
    "item": ("the product, with its option if one was chosen", "Harmony White (Matte)"),
    "items": ("the products", "Harmony White, Coral Grey"),
    "last": ("the number of the last topic shown", "8"),
    "limit": ("the number of free questions a day", ""),
    "line": ("the order line it's about: customer and quantity", "Asha × 20"),
    "link": ("the link. Keep it inside the link brackets, as in [text]({link})", ""),
    "login_url": ("the sign-in link", ""),
    "max": ("the most different products a cart can hold", ""),
    "missing_options": ("the option still needed", "Size"),
    "new_filter": ("the filter just added", "Finish: Glossy"),
    "new_filters": ("the filters the shopper just asked for", "Finish: Glossy"),
    "new_order_number": ("the new order's number, without the #", "1043"),
    "new_value": ("the option the shopper just asked for", "Glossy"),
    "option": ("the option the shopper typed", "900x900"),
    "option_type": ("the kind of option", "size"),
    "options": ("the options asked for", "Glossy, 300x300"),
    "options_set": ("the options already chosen", "Matte"),
    "order_number": ("the order number, without the #", "1042"),
    "order_or_orders": ("\"order\" for one, \"orders\" for more", ""),
    "original": ("what the shopper typed", "marbel"),
    "page": ("the page's title", "Shipping Policy"),
    "payment_method": ("the payment method", "Cash on delivery"),
    "period": ("the dates asked about", "December 01 – December 15, 2026"),
    "price": ("the price, without the currency symbol", "1499.00"),
    "product": ("the product's name", "Harmony White"),
    "products": ("the product names", "Harmony White and Coral Grey"),
    "qualifier": ("a word describing what was asked for", "Outdoor"),
    "qualifier_lower": ("the same word in small letters", "outdoor"),
    "quantity": ("how many", "20"),
    "question": ("the question the chat is waiting on", "How many would you like"),
    "reply": ("the chat's answer about the product", ""),
    "resolved_note": ("a note about products already sorted out, or nothing. Keep it at the end", ""),
    "sale_price": ("the sale price, without the currency symbol", "1199.00"),
    "search": ("what was searched for", "Search: marble"),
    "site": ("the website's name", "silfratiles.com"),
    "store_name": ("your store's name", ""),
    "suggestion": ("the closest match", "White Marble"),
    "term": ("a product type", "Mosaic"),
    "total": ("the order total, without the currency symbol", "23980.00"),
    "types": ("the possible matches", "White Marble or White Onyx"),
    "url": ("the support page link", ""),
    "variant": ("the chosen option", "Matte / 600x600"),
    "word": ("the word the shopper used", "white"),
}

# Where a placeholder means something different in one message.
_GUIDE_FOR_MESSAGE = {
    ("cart.added_channel", "items"): ("the products added, with quantities", "Harmony White ×20, Coral Grey ×15"),
    ("cart.full_channel", "items"): ("the products that couldn't be added", "Coral Grey ×15"),
    ("reorder.ready_link", "items"): ("the order's products, one per line", ""),
    ("reorder.no_link", "items"): ("the order's products, one per line", ""),
    ("search.results_for", "qualifier"): ("\" in total\" when the results come from two searches together, otherwise nothing. Put it straight after \"products\"", ""),
    ("options.how_many_variant", "variant"): ("the chosen option in brackets with a space in front, or nothing. Put it straight after {product}", " (Matte)"),
    ("cart.confirm_add", "variant"): ("the chosen option in brackets with a space in front, or nothing. Put it straight after {product}", " (Matte)"),
    ("flow.recap_asked", "question"): ("what the chat asked", "how many of Harmony White you'd like"),
    ("docs.menu_paged", "total"): ("the number of topics on the page", "14"),
    ("docs.menu_more", "total"): ("the number of topics on the page", "14"),
}

# The placeholders a message can't work without: a link, the content itself,
# what the shopper is asked to confirm or act on, or their only reference to
# an order or account. Every other placeholder is recommended, not required.
REQUIRED = {
    # Links
    "reorder.ready_link": ("checkout_url",),
    "signin.login_page": ("login_url",),
    "account.cant_change_links": ("address_url", "account_url"),
    "docs.read_more": ("link",),
    "support.whatsapp_link": ("link",),
    "support.more_details_channel": ("url",),
    # The content itself
    "cart.add_question": ("reply", "product"),
    "flow.exit_hint": ("question",),
    "flow.recap_asked": ("question",),
    # What the shopper is asked to confirm
    "cart.confirm_add": ("product", "variant", "quantity"),
    "options.add_this": ("product",),
    "flow.recap_add": ("item", "quantity"),
    "search.add_filter_prompt": ("current_filters", "new_filters"),
    "account.use_address": ("address",),
    # The shopper's only reference
    "order.placed": ("order_number",),
    "order.placed_detail": ("order_number",),
    "reorder.created": ("new_order_number",),
    "signin.signed_in_channel": ("email",),
    # Which items need the shopper to do something
    "cart.full_channel": ("items",),
    "reorder.out_of_stock": ("items",),
    "reorder.no_link": ("items",),
    "reorder.add_failed": ("items",),
    "reorder.some_failed": ("items",),
    "reorder.some_skipped": ("items",),
    "bulk.not_specific": ("items",),
    "bulk.no_longer_available": ("items",),
    "bulk.how_many": ("product",),
    "bulk.how_many_for": ("product", "customer"),
    "bulk.enter_quantity": ("product",),
    "bulk.option_not_found": ("product", "line"),
    "bulk.not_together": ("product", "line"),
    "bulk.combination_unavailable": ("product", "line"),
    # The options picker doesn't show on WhatsApp and Instagram.
    "bulk.need_option": ("product", "missing_options", "line"),
    "bulk.option_not_found_pick": ("product", "line"),
    "bulk.select_missing": ("product", "line"),
}


def required_for(key: str) -> list:
    return list(REQUIRED.get(key, ()))


def guide_for(key: str) -> list:
    """[{"name", "meaning", "example", "required"}] for message key's placeholders."""
    msg = _MESSAGES.get(key)
    if msg is None:
        return []
    out = []
    for name in msg.placeholders:
        meaning, example = _GUIDE_FOR_MESSAGE.get((key, name)) or PLACEHOLDER_GUIDE.get(name, ("filled in automatically", ""))
        out.append({"name": name, "meaning": meaning, "example": example.strip(),
                    "required": name in REQUIRED.get(key, ())})
    return out


GUIDE_HEADING = "Filled in automatically. Keep these in your text:"


def guide_text(key: str) -> str:
    """The guidance as plain text (the reply text file's Guidelines column)."""
    lines = [f"{{{g['name']}}}{' (required)' if g['required'] else ''}: {g['meaning']}" + (f", e.g. {g['example']}" if g["example"] else "")
             for g in guide_for(key)]
    return "\n".join([GUIDE_HEADING] + lines) if lines else ""


def _names(names: list) -> str:
    """"{a}", "{a} and {b}", "{a}, {b} and {c}"."""
    shown = ["{" + p + "}" for p in names]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _filled_in(key: str, names: list) -> str:
    if len(names) > 1:
        return "They're filled in automatically."
    meaning = next(g["meaning"] for g in guide_for(key) if g["name"] == names[0])
    return f"It's filled in with {meaning.split('. ')[0]}."


def _missing_error(key: str, missing: list) -> str:
    return f"Keep {_names(missing)} in the message. {_filled_in(key, missing)}"


def _extra_error(extra: list) -> str:
    return ", ".join("{" + p + "}" for p in extra) + " can't be used in this message."


def catalog(features: Optional[dict]) -> list:
    """Every message with the store's current text, for the admin pages."""
    edited = overrides_from(features)
    meta = meta_from(features)
    return [{
        "key": m.key,
        "group": m.group,
        "label": m.label,
        "where": m.where,
        "default": m.default,
        "text": edited.get(m.key, m.default),
        "edited": m.key in edited,
        "placeholders": m.placeholders,
        "required": required_for(m.key),
        "guide": guide_for(m.key),
        "last_edit": edit_info(meta.get(m.key), features),
    } for m in _MESSAGES.values()]


# ── Saving ───────────────────────────────────────────────────────────────────

def validate(edits) -> tuple:
    """Check a {key: text} batch from an admin page.

    Returns (changes, errors): changes maps key -> text to store, or None to
    reset that message to the default; errors maps key -> message. A batch
    with any error should be saved as a whole or not at all (apply_to_tenant
    saves nothing then).
    """
    changes, errors = {}, {}
    if not isinstance(edits, dict):
        return {}, {"_": "Send the messages as {key: text}."}
    for key, text in edits.items():
        msg = _MESSAGES.get(key)
        if msg is None:
            errors[key] = "Unknown message."
            continue
        if text is None:
            changes[key] = None
            continue
        if not isinstance(text, str):
            errors[key] = "The text must be a string."
            continue
        # Browsers send a text box's line breaks as \r\n.
        text = text.replace("\r\n", "\n")
        if not text.strip() or text.strip() == msg.default.replace("\r\n", "\n").strip():
            changes[key] = None
            continue
        if len(text) > MAX_LENGTH:
            errors[key] = f"Keep it under {MAX_LENGTH} characters."
            continue
        try:
            have = placeholders_of(text)
        except TemplateError as e:
            errors[key] = str(e)
            continue
        missing = [p for p in required_for(key) if p not in have]
        extra = [p for p in have if p not in msg.placeholders]
        if missing or extra:
            bits = []
            if missing:
                bits.append(_missing_error(key, missing))
            if extra:
                bits.append(_extra_error(extra))
            errors[key] = " ".join(bits)
            continue
        changes[key] = text
    return changes, errors


NOTICE_TEXT = "Check these messages. To save them as they are, save again."


def dropped(edits, features: Optional[dict]) -> dict:
    """{key: [names]}: the recommended placeholders each edit removes from the
    message's current text. One removed by an earlier save isn't listed again."""
    current = overrides_from(features)
    out = {}
    for key, text in validate(edits)[0].items():
        if text is None:
            continue
        msg = _MESSAGES[key]
        try:
            had = placeholders_of(current.get(key, msg.default))
        except TemplateError:
            had = msg.placeholders
        have = placeholders_of(text)
        gone = [p for p in msg.placeholders if p in had and p not in have]
        if gone:
            out[key] = gone
    return out


def notices(edits, features: Optional[dict], confirmed=None) -> dict:
    """{key: notice} for the admin to see before these edits are saved.

    confirmed lists the keys whose notice they have already seen. None means a
    page that doesn't show notices (an older plugin): it gets none.
    """
    if not isinstance(confirmed, list):
        return {}
    return {key: f"We recommend keeping {_names(gone)}. {_filled_in(key, gone)}"
            for key, gone in dropped(edits, features).items() if key not in confirmed}


def apply_to_tenant(tenant, edits, who: Optional[dict] = None) -> dict:
    """Validate and write edits onto tenant.features. Does NOT commit.

    who (editor()) is recorded as the last edit of each message whose saved
    text actually changes (a reset counts). Returns the errors; when there are
    any, nothing is changed.
    """
    changes, errors = validate(edits)
    if errors:
        return errors
    import tenant_features
    features = tenant_features.current(tenant)
    current = overrides_from(features)
    meta = meta_from(features)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    who = who or editor("", "")
    for key, text in changes.items():
        before = current.get(key)
        if text is None:
            current.pop(key, None)
        else:
            current[key] = text
        if current.get(key) != before:
            meta[key] = {"by": who.get("by", ""), "at": now, "via": who.get("via", "")}
    if current:
        features[FEATURE_KEY] = current
    else:
        features.pop(FEATURE_KEY, None)
    if meta:
        features[META_KEY] = meta
    tenant.features = features  # reassign: plain JSONB has no in-place change tracking
    return {}


# ── The messages ─────────────────────────────────────────────────────────────
# Default text = the wording the code used before replies became editable.
# Keep keys stable: stores' edits are saved under them.

# ── Greeting & general ────────────────────────────────────────────────────────
_m('greeting.welcome', 'Greeting & general', 'Welcome message', 'all',
   '👋 Hello! Welcome to {store_name}! How can I help you today?\n\nYou can ask me about our products, browse categories, check your orders, or search for something specific.')
_m('general.empty_message', 'Greeting & general', 'Shopper sent an empty message', 'all',
   'Please type a message! Try asking about our products, categories, or your orders.')
_m('general.not_understood', 'Greeting & general', "Bot didn't understand, offers a menu", 'all',
   "I'm sorry, I couldn't understand that. Can we start again? 🤔\n\nWhat would you like help with?\n• **Product** - Search or get info about a product\n• **Category** - Browse a product category\n• **Order** - Place a new order or check an existing one")
_m('general.unclear', 'Greeting & general', 'Not sure what the shopper means', 'all',
   "Sorry, I'm not sure what you mean. Are you looking for a product, or is this about an order?")
_m('general.not_for_bot', 'Greeting & general', "Something the bot can't help with", 'all',
   "Sorry, I can't help with that here. I can help with products and orders.")
_m('smalltalk.wellbeing', 'Greeting & general', 'Shopper asks how the bot is', 'all',
   "I'm doing well, thank you! How can I help you today?")
_m('smalltalk.about_bot', 'Greeting & general', 'Shopper asks who the bot is or what it does', 'all',
   "I'm this store's shopping assistant. I can help you find products, browse categories and check your orders.")
_m('smalltalk.thanks', 'Greeting & general', 'Shopper says thank you', 'all',
   "You're welcome! Is there anything else I can help you with?")
_m('smalltalk.goodbye', 'Greeting & general', 'Shopper says goodbye', 'all',
   'Thank you for chatting with us. Have a great day!')
_m('smalltalk.other', 'Greeting & general', 'Other small talk', 'all',
   "Got it! Let me know if you'd like to find a product or check an order.")
_m('general.goodbye', 'Greeting & general', 'Shopper ends the chat', 'all',
   "Thank you for chatting with {bot_name}! 👋 Have a great day! I'll close this chat now. Bye!")
_m('general.top_categories', 'Greeting & general', 'Intro above the top categories', 'all',
   'Here are our top categories to help you get started!')
_m('general.system_issue', 'Greeting & general', 'Something failed while answering', 'all',
   'I encountered a system issue while processing that. Can you try again?')
_m('general.store_unreachable', 'Greeting & general', "Store can't be reached", 'all',
   "I'm having trouble reaching the store right now, so I can't look that up. Please try again in a few minutes.")
_m('general.misconfigured', 'Greeting & general', "Store's chat isn't set up correctly", 'all',
   "This store's chat assistant isn't configured correctly. Please let the store owner know — no action was taken.")
_m('general.error_channel', 'Greeting & general', 'Something went wrong', 'channels',
   'Oops! Something went wrong. Please try again in a moment.')
_m('limits.daily_limit', 'Greeting & general', 'Store used all free questions for today', 'website',
   'This store has used all {limit} free questions for today.')
_m('limits.daily_limit_channel', 'Greeting & general', 'Daily question limit reached', 'channels',
   "Sorry, we can't answer more questions right now. Please try again tomorrow.")

# ── Cancel & steps ────────────────────────────────────────────────────────────
_m('flow.cancelled', 'Cancel & steps', 'Shopper cancels a step', 'all',
   "No problem! I've cancelled that. Is there anything else I can help with? 😊")
_m('flow.order_cancelled', 'Cancel & steps', 'Shopper cancels an order step', 'all',
   'No problem! Order cancelled. Is there anything else I can help with?')
_m('flow.no_thanks', 'Cancel & steps', 'Shopper says no thanks', 'all',
   'No problem! Let me know if you need anything else.')
_m('flow.no_add', 'Cancel & steps', 'Shopper declines adding to cart', 'all',
   'No problem! What else are you looking for?')
_m('flow.filters_cleared', 'Cancel & steps', 'Search cleared', 'all',
   "No problem — I've cleared that. What would you like to look for?")
_m('flow.search_again', 'Cancel & steps', 'Ask what to search for after clearing', 'all',
   'No problem — what would you like to search for?')
_m('flow.enter_quantity', 'Cancel & steps', 'Waiting for a quantity', 'all',
   'Please enter a quantity (e.g. **5**)')
_m('flow.exit_hint', 'Cancel & steps', 'How to leave a step', 'all',
   '{question}.\n\nSay **Cancel** to exit and start a new search.')
_m('flow.hint_variant', 'Cancel & steps', 'Step hint: pick a variant', 'all',
   'Please select a variant from the options above')
_m('flow.hint_cart_confirm', 'Cancel & steps', 'Step hint: yes or no to add to cart', 'all',
   'Please reply **Yes** to add to cart or **No** to skip')
_m('flow.hint_bulk_product', 'Cancel & steps', 'Step hint: enter a product name', 'all',
   'Please enter a product name')
_m('flow.hint_bulk_quantity', 'Cancel & steps', 'Step hint: enter a quantity (bulk order)', 'all',
   'Please enter a quantity')
_m('flow.hint_bulk_lines', 'Cancel & steps', 'Step hint: enter order lines', 'all',
   'Please enter your order lines')
_m('flow.hint_default', 'Cancel & steps', 'Step hint: any other step', 'all',
   'Please complete the current step')
_m('flow.recap_add', 'Cancel & steps', 'Recap: add to cart?', 'all',
   '**Add {item} ×{quantity} to your cart?**')
_m('flow.recap_add_hint', 'Cancel & steps', 'Recap: how to search instead', 'all',
   'Looking for something else? Tap **No thanks** first, then type your search.')
_m('flow.recap_intro', 'Cancel & steps', 'Recap: opening line', 'all',
   "Just to recap, I'm still waiting for one answer before we move on:")
_m('flow.recap_tap_yes', 'Cancel & steps', 'Recap: how to say yes', 'all',
   '• Tap **Yes, add it** to add it to your cart')
_m('flow.recap_tap_no', 'Cancel & steps', 'Recap: how to say no', 'all',
   '• Tap **No thanks** to skip it')
_m('flow.recap_order_number', 'Cancel & steps', 'Recap: still need an order number', 'all',
   'Please give the order number (e.g. **#12345**), or say **my last order**.')
_m('flow.recap_waiting', 'Cancel & steps', 'Recap: still waiting for an answer', 'all',
   "Just to recap, I'm still waiting for one answer before we move on.")
_m('flow.recap_asked', 'Cancel & steps', 'Recap: what was asked', 'all',
   'I asked {question}.')
_m('flow.question_quantity', 'Cancel & steps', 'Recap question: how many', 'all',
   "how many of {item} you'd like")
_m('flow.question_option', 'Cancel & steps', 'Recap question: which option', 'all',
   "which option of {item} you'd like")
_m('flow.question_reorder', 'Cancel & steps', 'Recap question: which order to reorder', 'all',
   "which order you'd like to reorder")
_m('flow.recap_cancel_hint', 'Cancel & steps', 'Recap: how to cancel', 'all',
   'Want to do something else instead? Tap **Cancel** to stop this step, then type your new request.')
_m('flow.ask_product', 'Cancel & steps', "Ask what product they're looking for", 'all',
   'Sure! What product or category are you looking for? You can tell me a product name, category, or describe what you need.')
_m('flow.show_categories', 'Cancel & steps', 'Before showing categories', 'all',
   'Let me show you our categories!')
_m('flow.ask_order_product', 'Cancel & steps', 'Ask which product to order', 'all',
   'I can help you place an order! 🛒\n\nWhich product would you like to order? You can tell me the product name and quantity.')
_m('flow.no_order_number', 'Cancel & steps', 'No order number given', 'all',
   "I didn't catch an order number. Please provide the order number (e.g., #12345), or say 'my last order' to reorder your most recent purchase.")

# ── Search & products ─────────────────────────────────────────────────────────
_m('search.ask', 'Search & products', 'Ask what to search for', 'all',
   'What would you like to search for?')
_m('search.nothing_to_continue', 'Search & products', 'Nothing to load more of', 'all',
   "I don't have a search to continue loading — what would you like to look for?")
_m('search.perfect_match_for', 'Search & products', 'One exact match, with search', 'all',
   'I found the perfect match for {search}! 🎯')
_m('search.perfect_match', 'Search & products', 'One exact match', 'all',
   'I found the perfect match! 🎯')
_m('search.found_for_some', 'Search & products', 'Intro when only some named products were found', 'all',
   "Here's what I found for {search}:")
_m('search.found_one', 'Search & products', 'Found one product', 'all',
   'Found **{product}** 🎯')
_m('search.results_for_category', 'Search & products', 'Results for a category', 'all',
   'Here are **{count}** products for {search}! 📂')
_m('search.results_for', 'Search & products', 'Results for a search', 'all',
   'Found **{count}** products{qualifier} for {search}! ✨')
_m('search.results', 'Search & products', 'Results (no search text)', 'all',
   'Found **{count}** products! 🛍️')
_m('search.results_found', 'Search & products', 'Results found', 'all',
   'Here are **{count}** products I found! 🛍️')
_m('search.no_subcategory', 'Search & products', 'No such sub-category, showing all', 'all',
   "We don't have a specific **{qualifier} {category}** sub-category, but here are all **{count}** products for {search} — many of these work great for **{qualifier_lower}** use! 📂")
_m('search.popular_for', 'Search & products', 'Most popular for a search', 'all',
   'Here are our **{count}** most popular products for {search}!')
_m('search.popular', 'Search & products', 'Most popular', 'all',
   'Here are our **{count}** most popular products!')
_m('search.similar', 'Search & products', 'Similar products', 'all',
   'Here are some products similar to **{product}** that you might like! ✨')
_m('search.pairs_with', 'Search & products', 'Products that pair with a past order', 'all',
   'I see you previously ordered **{product}**! Here are some options that pair with it:')
_m('search.categories_count', 'Search & products', 'Category list with count', 'all',
   'Here are our **{count}** product categories! 📂')
_m('search.categories', 'Search & products', 'Category list', 'all',
   'Here are our product categories! 📂')
_m('search.catalog_intro', 'Search & products', 'Intro above categories and tags', 'all',
   "Here's our catalog — browse by category or tag:")
_m('search.missing_named', 'Search & products', 'Named products not available', 'all',
   '{products} {is_are} not available right now.')
_m('search.no_results', 'Search & products', 'No products match', 'all',
   "I couldn't find any products matching {search}. 😕\n\nTry broadening your search or ask me about:\n• Our product collections\n• Available categories\n• Specific finishes or colors")
_m('search.no_type_in_category', 'Search & products', 'Type not carried in a category', 'all',
   "I couldn't find any **{term} {category}** in our catalog. We may not carry that specific type.")
_m('search.no_combination', 'Search & products', "Filters don't match together", 'all',
   "No products match all of these together:\n\n{filters}\n\nEach filter on its own may have results — it's the combination that's empty. Try removing one, or tap a filter below to drop it.")
_m('search.no_match_in_category', 'Search & products', 'No match, browse the category', 'all',
   'No products match {filters} in our catalog.\n\nTry a different value, or browse all **{category}** instead.')
_m('search.no_match_category', 'Search & products', 'Nothing in the category matches', 'all',
   "I couldn't find any **{category}** matching your search.")
_m('search.no_match_with_filters', 'Search & products', 'New filter + current filters match nothing', 'all',
   "I don't see any products matching {new_filter} along with your current filters ({current_filters}).")
_m('search.no_match_filter', 'Search & products', 'New filter matches nothing', 'all',
   "I don't see any products matching {new_filter}.")
_m('search.suggestion_results', 'Search & products', 'Results for a suggested filter', 'all',
   'Here are results for **{filter}**:')
_m('search.suggestion_none', 'Search & products', 'Suggested filter also has nothing', 'all',
   'No products found for **{filter}** either. Try a different filter.')
_m('search.no_match_filters_labeled', 'Search & products', 'No products for these filters', 'all',
   'No products found for {filters}.\n\nTap **New Search** to start over, or try a different filter.')
_m('search.no_match_filters', 'Search & products', 'No products match the filters', 'all',
   'No products match those filters.\n\nTap **New Search** to start over.')
_m('search.narrow_prompt', 'Search & products', 'Narrow current results?', 'all',
   "You're currently looking at **{current_value}** {option_type} products. Would you like to narrow to products available in **both {current_value} and {new_value}**, or switch to {new_value} only?")
_m('search.add_filter_prompt', 'Search & products', 'Add to current filters?', 'all',
   "You're currently filtering by **{current_filters}**. Would you like to add **{new_filters}** to your current filters, or replace them?")
_m('search.typo_switched', 'Search & products', 'Spelling corrected, showing results', 'all',
   'Couldn\'t find "{original}" — showing results for **{corrected}** instead.')
_m('search.typo_corrected', 'Search & products', 'Spelling corrected', 'all',
   'I corrected "{original}" to **{corrected}**.')
_m('search.typos_switched', 'Search & products', 'Several spellings corrected, showing results', 'all',
   "Couldn't find an exact match for a couple of terms, so I corrected: {corrections}.")
_m('search.typos_corrected', 'Search & products', 'Several spellings corrected', 'all',
   'I corrected a couple of terms: {corrections}.')
_m('search.typo_which', 'Search & products', 'Several matches for a misspelling', 'all',
   "I found multiple matches for '{original}'. Which did you mean?")
_m('search.did_you_mean_type', 'Search & products', 'Word fits more than one filter', 'all',
   'You mentioned **{word}** — did you mean {types}?')
_m('search.multiple_matches', 'Search & products', 'Several matches for a word', 'all',
   "I found multiple matches for '{word}'. Which one did you mean to {action}?")
_m('search.exclude_confirm', 'Search & products', 'No exact match, exclude?', 'all',
   "I don't have an exact match for '{word}'. Did you mean to **EXCLUDE** {suggestion}?")
_m('search.near_match', 'Search & products', 'No exact match, one close match', 'all',
   "I don't have an exact match for '{word}', but I do have **{suggestion}**.")
_m('search.near_matches', 'Search & products', 'No exact matches, close matches', 'all',
   "I don't have exact matches, but I found **{products}**.")
_m('search.alternatives_ask', 'Search & products', 'Ask which product to find alternatives for', 'all',
   "I'd love to show you similar items! 🔍\n\nWhich specific product would you like to find alternatives for?")
_m('search.no_alternatives', 'Search & products', 'No alternatives found', 'all',
   "I couldn't find any direct alternatives for **{product}**. 😕\n\nTry browsing its category to see all our other options!")
_m('sale.not_found', 'Search & products', 'Product not found for a sale check', 'all',
   "I couldn't find **{product}** in our catalog to check its sale status.")
_m('sale.on_sale_regular', 'Search & products', 'On sale (with regular price)', 'all',
   'Yes! 🏷️ **{product}** is on sale for {currency}{sale_price} (regular {currency}{price}).')
_m('sale.on_sale', 'Search & products', 'On sale', 'all',
   'Yes! 🏷️ **{product}** is currently on sale at {currency}{price}.')
_m('sale.not_on_sale', 'Search & products', 'Not on sale', 'all',
   "No, **{product}** isn't currently on sale. It's priced at {currency}{price}.")
_m('product.out_of_stock_unavailable', 'Search & products', 'Product out of stock and unavailable', 'all',
   'This product is currently out of stock and unavailable.')
_m('product.out_of_stock_sorry', 'Search & products', 'Product out of stock, explore others', 'all',
   "I'm so sorry, but **{product}** is currently out of stock! 😔\n\nPlease feel free to explore our other options.")

# ── Product options ───────────────────────────────────────────────────────────
_m('options.product_not_found', 'Product options', 'Product not found for an options check', 'all',
   "I couldn't find **{product}** in our catalog to check its {option_type} options. Try searching for it by name, or ask: *'Show me {product} products'*")
_m('options.no_match', 'Product options', 'Product has no such option', 'all',
   "I couldn't find **{product}** matching **{options}**. 😕\n\nTry asking: *'What variations does {product} come in?'* to see all available options.")
_m('options.no_match_variations', 'Product options', 'No matching variations', 'all',
   "I found **{product}** but couldn't find matching variations. 😕\n\nTry asking: *'What variations does {product} come in?'*")
_m('options.no_match_variations_for', 'Product options', 'No matching variations for the chosen options', 'all',
   "I found **{product}** but couldn't find matching variations for **{options}**. 😕\n\nTry asking: *'What variations does {product} come in?'*")
_m('options.matching_variations', 'Product options', 'Matching variations heading', 'all',
   'Found **{count}** matching variation(s):')
_m('options.not_retrieved', 'Product options', "Couldn't read a product's options", 'all',
   "I found **{product}** but couldn't retrieve its {options} options. Try: *'What variations does {product} come in?'*")
_m('options.requested_available', 'Product options', 'Options asked about (heading)', 'all',
   '**{product}** — available options:')
_m('options.available_for', 'Product options', 'All options of a product', 'all',
   'Here are the available options for **{product}**:')
_m('options.requested', 'Product options', 'Options asked about', 'all',
   'Here are the requested options for **{product}**:')
_m('options.requested_not_found', 'Product options', 'Options asked about not found, showing all', 'all',
   "I couldn't find those specific options, but here are all available options for **{product}**:")
_m('options.all_available', 'Product options', 'All available options', 'all',
   'Here are all the available options for **{product}**:')
_m('options.which_variant', 'Product options', 'Which variant to order', 'all',
   "I'd love to order **{product}** for you! Which variant would you like? Please specify your options.")
_m('options.choose_variant', 'Product options', 'Choose from the options', 'all',
   "I'd love to order **{product}** for you! To make sure I get the right one, please choose from the following options:")
_m('options.exact_variant_not_found', 'Product options', 'Exact variant not found', 'all',
   "Sorry, I couldn't find that exact variant.")
_m('options.variant_out_of_stock_choose', 'Product options', 'Variant out of stock, pick another', 'all',
   "I'm sorry, but that specific variant is currently out of stock! 😔\n\nWould you like to choose a different finish or size?")
_m('options.variant_out_of_stock', 'Product options', 'Variant out of stock', 'all',
   "I'm sorry, but that specific variant is currently out of stock! 😔")
_m('options.add_this', 'Product options', "Here's the product, add to cart?", 'all',
   "Here's **{product}**.\n\nWould you like to add it to your cart?")
_m('options.selected_how_many', 'Product options', 'Variant picked, how many?', 'all',
   "Great choice! Here's what you selected:\n\n**Product:** {product}\n**Variant:** {variant}\n\nHow many would you like to order? Type any number of quantities you need in the chat. 🛒")
_m('options.selected_how_many_alt', 'Product options', 'Variant picked, how many? (second wording)', 'all',
   "Great choice! Here's what you selected:\n\n**Product:** {product}\n**Variant:** {variant}\n\nHow many would you like to order? How many do you need? Type any number of quantities you need in the chat. 🛒")
_m('options.need_more', 'Product options', 'Found it, need more options', 'all',
   'Great, I found **{product}** in your selected options! I just need a bit more info:')
_m('options.which_combination', 'Product options', 'Which combination?', 'all',
   'Which combination would you like?')
# WooCommerce's own wording, so the chat says what the product page says.
_m('options.unavailable', 'Product options', 'Combination unavailable', 'all',
   'Sorry, this product is unavailable. Please choose a different combination or a different product.')
_m('options.no_match_selection', 'Product options', 'Nothing matches the selection', 'all',
   'Sorry, no products matched your selection. Please choose a different combination or a different product.')
_m('options.closest_one', 'Product options', 'Closest available option (one)', 'all',
   'Closest available option:')
_m('options.closest_many', 'Product options', 'Closest available options (several)', 'all',
   'Closest available options:')
_m('options.matching_one', 'Product options', "One option matching the shopper's filters", 'all',
   'Here is the **{count}** matching {filters}:')
_m('options.matching_many', 'Product options', "Options matching the shopper's filters", 'all',
   'Here are the **{count}** matching {filters}:')
_m('options.matching_other_one', 'Product options', 'One option matching the other filters', 'all',
   'Here is the **{count}** matching your other filters:')
_m('options.matching_other_many', 'Product options', 'Options matching the other filters', 'all',
   'Here are the **{count}** matching your other filters:')
_m('options.wrong_category', 'Product options', 'Product is in another category', 'all',
   "**{product}** is not available in the **{category}** category — it's part of **{categories}**.")
_m('options.single_product', 'Product options', 'Product has no variations', 'all',
   "**{product}** is a single standard product and doesn't come in multiple variations. Here's the item:")
_m('options.name_not_found', 'Product options', 'Product name not found', 'all',
   "I couldn't find **{product}** in our catalog. Could you double-check the product name?")
_m('options.product_out_of_stock', 'Product options', 'Product out of stock', 'all',
   "I'm so sorry, but **{product}** is currently out of stock!")
_m('options.how_many_variant', 'Product options', 'How many (with variant)?', 'all',
   'Sure, I can order **{product}**{variant} for you! How many do you need? Type any number of quantities you need in the chat. 🛒')
_m('options.how_many', 'Product options', 'How many?', 'all',
   'Sure, I can order **{product}** for you! How many do you need? Type any number of quantities you need in the chat. 🛒')
_m('options.pick_before_add', 'Product options', 'Pick a version before adding', 'all',
   "I need to know which version of **{product}** you'd like before I add it to your cart.")

# ── Cart ──────────────────────────────────────────────────────────────────────
_m('cart.show', 'Cart', 'Showing the cart', 'website',
   "Here's your cart! 🛒")
_m('cart.adding', 'Cart', 'Adding to cart', 'website',
   'Adding **{product}** to your cart... 🛒')
_m('cart.which_remove', 'Cart', 'Which item to remove', 'website',
   'Which item would you like to remove? Tap it in your cart.')
_m('cart.removing', 'Cart', 'Removing an item', 'website',
   'Removing that item from your cart...')
_m('cart.which_update', 'Cart', "Which item's quantity to change", 'website',
   "Which item's quantity would you like to update? Tap it in your cart.")
_m('cart.updating', 'Cart', 'Changing a quantity', 'website',
   'Updating quantity to {quantity}...')
_m('cart.to_checkout', 'Cart', 'Going to checkout', 'website',
   'Taking you to checkout! 🧾')
_m('cart.confirm_add', 'Cart', 'Confirm: add to cart?', 'all',
   'Got it — add **{product}**{variant} ×{quantity} to your cart?')
_m('cart.adding_qty', 'Cart', 'Adding with quantity', 'all',
   'Adding **{product}** ×{quantity} to your cart…')
_m('cart.add_question', 'Cart', 'Add this product to your cart?', 'all',
   '{reply}\n\nWould you like to add **{product}** to your cart?')
_m('cart.added', 'Cart', 'Added to cart', 'website',
   '✅ Added **{product}** ×{quantity} to your cart.')
_m('cart.add_failed', 'Cart', "Couldn't add to cart", 'website',
   "⚠️ Couldn't add **{product}** to your cart. Please try again.")
_m('cart.empty_channel', 'Cart', 'Cart is empty', 'channels',
   "Your cart is empty. Tell me what you'd like to add and I'll put it in.")
_m('cart.checkout_channel', 'Cart', 'Checkout link text', 'channels',
   "Tap below to review your order and pay on the store's secure checkout.")
_m('cart.full_channel', 'Cart', 'Cart is full', 'channels',
   "Your cart is full ({max} different items), so I couldn't add: {items}.")
_m('cart.too_long_channel', 'Cart', 'Too many items to open from chat', 'channels',
   "Your cart has too many different items to open from this chat. Please finish on the store's website.")
_m('cart.added_channel', 'Cart', 'Added to cart (Instagram/WhatsApp)', 'channels',
   'Added to your cart: {items}.\nSay "view cart" or "checkout" when you\'re ready.')

# ── Orders ────────────────────────────────────────────────────────────────────
_m('order.ask_product', 'Orders', 'What would you like to order?', 'all',
   'What would you like to order? You can tell me a product name.')
_m('order.need_product_name', 'Orders', 'Order without a product name', 'all',
   "To place an order, please include the product name! For example, you can type: **'I want to order Plumeria'**.")
_m('order.placed_detail', 'Orders', 'Order placed (with details)', 'all',
   '✅ **Order #{order_number} placed successfully!**\n\n**Product:** {product}\n**Quantity:** {quantity}\n**Total:** {currency}{total}\n**Payment Mode:** {payment_method}')
_m('order.log_in_to_order', 'Orders', 'Log in to place an order', 'all',
   '⚠️ Please log in to place an order.')
_m('order.placed', 'Orders', 'Order placed', 'website',
   '✅ Order #{order_number} placed.')
_m('order.out_of_stock', 'Orders', 'Product out of stock (quick order)', 'all',
   "I'm so sorry, but **{product}** is currently out of stock!")
_m('order_status.none_email_period', 'Orders', 'No orders for an email in a period', 'all',
   "I couldn't find any orders for **{email}** from {period}.")
_m('order_status.none_email', 'Orders', 'No orders for an email', 'all',
   "I couldn't find any orders for **{email}**.")
_m('order_status.none_period', 'Orders', 'No orders in a period (order status)', 'all',
   "I couldn't find any orders from {period}.")
_m('order_status.none', 'Orders', 'No recent orders', 'all',
   "I couldn't find any recent orders on your account.")
_m('order_status.found_email_period', 'Orders', 'Orders for an email in a period', 'all',
   'I found {count} orders for **{email}** from {period}. Tap one to see its status.', channel_key='order_status.found_email_period_channel')
_m('order_status.found_email_period_channel', 'Orders', 'Orders for an email in a period (Instagram & WhatsApp)', 'channels',
   'I found {count} orders for **{email}** from {period}. Pick one below to see its status.')
_m('order_status.found_email', 'Orders', 'Orders for an email', 'all',
   'I found {count} orders for **{email}**. Tap one to see its status.', channel_key='order_status.found_email_channel')
_m('order_status.found_email_channel', 'Orders', 'Orders for an email (Instagram & WhatsApp)', 'channels',
   'I found {count} orders for **{email}**. Pick one below to see its status.')
_m('order_status.found_period', 'Orders', 'Orders in a period', 'all',
   'I found {count} orders from {period}. Tap one to see its status.', channel_key='order_status.found_period_channel')
_m('order_status.found_period_channel', 'Orders', 'Orders in a period (Instagram & WhatsApp)', 'channels',
   'I found {count} orders from {period}. Pick one below to see its status.')
_m('order_status.found', 'Orders', 'Recent orders', 'all',
   'I found {count} recent orders. Tap one to see its status.', channel_key='order_status.found_channel')
_m('order_status.found_channel', 'Orders', 'Recent orders (Instagram & WhatsApp)', 'channels',
   'I found {count} recent orders. Pick one below to see its status.')
_m('order.last_order_title', 'Orders', 'Last order heading', 'all',
   '📦 **Your Last Order** (#{order_number})')
_m('order_history.none_period_you', 'Orders', 'You have no orders in a period', 'all',
   "📭 You don't have any orders from {period}.")
_m('order_history.none_period', 'Orders', 'No orders in a period (order history)', 'all',
   '📭 No orders found from {period}.')
_m('order_history.none_yet', 'Orders', 'No orders yet', 'all',
   "It looks like you haven't placed any orders yet! 🛍️\n\nBrowse our products and place your first order.")
_m('order_history.none_yet_short', 'Orders', 'No orders yet (short)', 'all',
   "You don't have any orders yet! 🛍️\n\nBrowse our products and place your first order.")
_m('order_history.none', 'Orders', 'No orders found', 'all',
   'No orders found.')
_m('order_history.store_period', 'Orders', 'Store-wide orders in a period', 'all',
   '📦 Here {is_are} {count} {order_or_orders} store-wide from {period}. Tap any to see full details.', channel_key='order_history.store_period_channel')
_m('order_history.store_period_channel', 'Orders', 'Store-wide orders in a period (Instagram & WhatsApp)', 'channels',
   '📦 Here {is_are} {count} {order_or_orders} store-wide from {period}. Pick one below to see full details.')
_m('order_history.yours_period', 'Orders', 'Your orders in a period', 'all',
   '📦 Here {is_are} your {count} {order_or_orders} from {period}. Tap any to see full details.', channel_key='order_history.yours_period_channel')
_m('order_history.yours_period_channel', 'Orders', 'Your orders in a period (Instagram & WhatsApp)', 'channels',
   '📦 Here {is_are} your {count} {order_or_orders} from {period}. Pick one below to see full details.')
_m('order_history.store_recent', 'Orders', 'Store-wide recent orders', 'all',
   '📦 Here {is_are} the {count} most recent {order_or_orders} store-wide. Tap any to see full details.', channel_key='order_history.store_recent_channel')
_m('order_history.store_recent_channel', 'Orders', 'Store-wide recent orders (Instagram & WhatsApp)', 'channels',
   '📦 Here {is_are} the {count} most recent {order_or_orders} store-wide. Pick one below to see full details.')
_m('order_history.yours_recent', 'Orders', 'Your recent orders', 'all',
   '📦 Here {is_are} your {count} most recent {order_or_orders}. Tap any to see full details.', channel_key='order_history.yours_recent_channel')
_m('order_history.yours_recent_channel', 'Orders', 'Your recent orders (Instagram & WhatsApp)', 'channels',
   '📦 Here {is_are} your {count} most recent {order_or_orders}. Pick one below to see full details.')
_m('order.log_in_last_order', 'Orders', 'Log in to see the last order', 'all',
   "I can show you your most recent order! 📦\n\nPlease make sure you're logged in so I can retrieve your order history.")
_m('order.log_in_history', 'Orders', 'Log in to see order history', 'all',
   "I'd love to show your order history! 📦\n\nPlease make sure you're logged in so I can retrieve your orders.")
_m('order.detail_unavailable', 'Orders', 'Order details not available', 'all',
   'Order details not available.')
_m('past.log_in', 'Orders', 'Log in to check past orders', 'all',
   "I'd love to check your past orders! 🔍\n\nPlease log in to view your history.")
_m('past.order_not_found', 'Orders', 'Order number not found', 'all',
   "I couldn't find order #{order_number} in your recent history. Please check the order number and try again!")
_m('past.none', 'Orders', 'No past orders', 'all',
   "It looks like you don't have any past orders yet. Try searching for a specific style or color!")
_m('past.not_bought', 'Orders', 'Product not in past orders', 'all',
   "No, I don't see **{product}** in your recent order history. 😕")
_m('past.no_match', 'Orders', 'No past purchases match', 'all',
   "No, I don't see any past purchases matching **{filter}**. 😕\n\nTry searching our full catalog!")
_m('past.order_products', 'Orders', 'Products from an order', 'all',
   'Here are the products from order **#{order_number}**! 📦')
_m('past.bought_before', 'Orders', 'Yes, ordered before', 'all',
   'Yes, you have ordered **{product}** before! Here are the details of your past purchase(s): 🎯')
_m('past.matching', 'Orders', 'Past purchases matching', 'all',
   'Here are your previous purchases matching **{filter}**! 🎯')
_m('past.recent', 'Orders', 'Recent purchases', 'all',
   'Here are your recent purchases: 🎯')

# ── Reorder ───────────────────────────────────────────────────────────────────
_m('reorder.which', 'Reorder', 'Which order to reorder', 'all',
   "Which order would you like to reorder? 🔄\n\nPlease provide the order number (e.g., #12345), or simply say 'my last order'.")
_m('reorder.out_of_stock', 'Reorder', 'Items out of stock', 'all',
   "I'm sorry, but I cannot duplicate this order because the following items are currently out of stock: **{items}**.")
_m('reorder.ready_link', 'Reorder', 'Reorder ready with checkout link', 'all',
   "🛒 **Your reorder is ready** (items from order #{order_number})\n\n{items}\n\n[Continue to checkout]({checkout_url}) to review your order and pay on the store's secure checkout.")
_m('reorder.no_link', 'Reorder', "Couldn't prepare a checkout link", 'all',
   "🔄 **Items identified** (from order #{order_number})\n\n{items}\n\n⚠️ I couldn't prepare a checkout link for these items. You can add them to your cart from the store, or contact support.")
_m('reorder.website_only', 'Reorder', 'Reorder only from the website', 'channels',
   "I can only put a reorder in your cart from the store's website. Please open the store and ask me again there.")
_m('reorder.add_failed', 'Reorder', "Couldn't add the order's items", 'all',
   "🔄 I couldn't add the items from order #{order_number} to your cart ({items}). Search for them and pick the options you want.")
_m('reorder.added', 'Reorder', 'Reorder added to cart', 'all',
   '🛒 **Reorder added to your cart** (items from order #{order_number})')
_m('reorder.some_failed', 'Reorder', "Some items couldn't be added", 'all',
   "I couldn't add {items}. The options on that item need to be picked again, so search for it and choose the one you want.")
_m('reorder.review_cart', 'Reorder', 'Review the cart, then check out', 'all',
   "Review your cart, then check out when you're ready.")
_m('reorder.too_many', 'Reorder', 'Too many items to reorder from chat', 'all',
   "🔄 Order #{order_number} has too many items to reorder from this chat. Please reorder it on the store's website.")
_m('reorder.ready', 'Reorder', 'Reorder ready', 'all',
   '🛒 **Reorder ready** (items from order #{order_number})')
_m('reorder.some_skipped', 'Reorder', 'Some items left out', 'all',
   "I couldn't include {items}. The options on that item need to be picked again, so search for it and choose the one you want.")
_m('reorder.placed_title', 'Reorder', 'Reorder placed heading', 'all',
   '🔄 **Reorder placed** (based on order #{order_number})')
_m('reorder.created', 'Reorder', 'New order created', 'all',
   '✅ New order **#{new_order_number}** created successfully with status **Processing**.')
_m('reorder.not_created', 'Reorder', "New order couldn't be created", 'all',
   '⚠️ Items identified — but the new order could not be created automatically. Please place the order manually or contact support.')
_m('reorder.no_orders', 'Reorder', 'No orders to reorder from', 'all',
   "You don't have any previous orders to reorder from yet! 🛍️\n\nBrowse our products and place your first order.")
_m('reorder.log_in', 'Reorder', 'Log in to reorder', 'all',
   "I can reorder from your last purchase! 🔄\n\nPlease make sure you're logged in first.")

# ── Bulk order ────────────────────────────────────────────────────────────────
_m('bulk.start', 'Bulk order', 'Start a bulk order', 'all',
   "Tell me everything you'd like to order, with as many products as you like, and I'll add them all to your cart.\r\n\r\n**Example:**\r\n*Order 20 Harmony White, 15 Coral Grey*")
_m('bulk.not_parsed', 'Bulk order', "Couldn't read any lines", 'all',
   "I couldn't parse any order lines from that. Please try again.")
_m('bulk.cancelled_one', 'Bulk order', 'Order cancelled', 'all',
   'Order cancelled. What else can I help you with?')
_m('bulk.cancelled', 'Bulk order', 'Bulk order cancelled', 'all',
   'Bulk order cancelled. What else can I help you with?')
_m('bulk.others_resolved', 'Bulk order', 'Other lines already sorted', 'all',
   '{count} other line(s) already resolved.')
_m('bulk.which_product', 'Bulk order', 'Which product and quantity', 'all',
   'What product and quantity would you like to order?{resolved_note}')
_m('bulk.how_many', 'Bulk order', 'How many of a product', 'all',
   'How many **{product}** shall I order?')
_m('bulk.how_many_for', 'Bulk order', 'How many for a customer', 'all',
   'How many **{product}** for **{customer}**?')
_m('bulk.enter_quantity', 'Bulk order', 'Enter a quantity', 'all',
   'Please enter a quantity for **{product}** (e.g. 1, 5, 10):')
_m('bulk.added', 'Bulk order', 'Items added', 'all',
   'Added {count} item(s) to your cart 🛒')
_m('bulk.nothing_added', 'Bulk order', 'Nothing added', 'all',
   "I couldn't add anything to your cart.")
_m('bulk.not_specific', 'Bulk order', 'Options not specific enough', 'all',
   "I couldn't add {items} — the options weren't specific enough. Search for it and pick the variant you want.")
_m('bulk.no_longer_available', 'Bulk order', 'Product no longer available', 'all',
   "{items} is no longer available in the catalogue, so I left it out. Search for it and I'll show you what's in stock.")
_m('bulk.unmatched', 'Bulk order', "Lines that didn't match", 'all',
   "{count} line(s) I couldn't match to a product were skipped.")
_m('bulk.no_products', 'Bulk order', 'No products in the message', 'all',
   "I couldn't find any products in that message. Try the format:\r\n\r\n**Example:**\r\n*Order 20 Harmony White, 15 Coral Grey*")
_m('bulk.option_not_found', 'Bulk order', 'Option not in catalog', 'all',
   "I couldn't find **{option}** for **{product}** — that option isn't in the catalog. Please pick from the available options instead ({line}):")
_m('bulk.not_together', 'Bulk order', "Options don't go together", 'all',
   "**{product}** isn't made in {options} together, so I couldn't tell which one you wanted. Pick either one below and the other list updates to what's actually available with it — options that don't pair are struck through ({line}):")
_m('bulk.combination_unavailable', 'Bulk order', 'Combination unavailable (bulk order)', 'all',
   "{options} isn't available in that combination for **{product}**. Pick the options you want below — anything that doesn't pair with your choice is struck through ({line}):")
_m('bulk.need_option', 'Bulk order', 'One more option needed', 'all',
   '**{product}** — {options_set} is set. Just need the {missing_options} ({line}):')
_m('bulk.option_not_found_pick', 'Bulk order', 'Option not found, pick from the list', 'all',
   "I couldn't find {options} for **{product}** — please pick from the available options ({line}):")
_m('bulk.select_missing', 'Bulk order', 'Pick the missing details', 'all',
   'Please select the missing product details for **{product}** ({line}):')

# ── Sign-in & account ─────────────────────────────────────────────────────────
_m('signin.prompt_channel', 'Sign-in & account', 'Sign in to see orders', 'channels',
   "To show your orders, please sign in once with your account at this store. It only takes a moment, and you won't need to do it again on this chat.")
_m('signin.not_available_channel', 'Sign-in & account', 'Order details not available in this chat', 'channels',
   "I can't show order or account details in this chat yet. You can see them on our website, and I'm happy to help with products here.")
_m('signin.already', 'Sign-in & account', 'Already signed in', 'website',
   "You're already signed in, so I can show your orders here.")
_m('signin.already_channel', 'Sign-in & account', 'Already signed in (with email)', 'channels',
   "You're already signed in{as_email}, so I can show your orders here. Not you? Reply Sign out.")
_m('signin.login_page', 'Sign-in & account', 'Sign in on the login page', 'website',
   "You can sign in on the store's [login page]({login_url}). After that, I can show your orders here.")
_m('signin.account_link', 'Sign-in & account', 'Sign in from the account link', 'website',
   'You can sign in with the account link at the top of the store. After that, I can show your orders here.')
_m('signin.signed_in_channel', 'Sign-in & account', 'Signed in', 'channels',
   '✅ Signed in as {email}. Not you? Reply Sign out.')
_m('signin.signed_out_channel', 'Sign-in & account', 'Signed out', 'channels',
   "You're signed out of this chat. I can still help you find products; to see your orders again, just ask and I'll send a sign-in link.")
_m('signin.not_signed_in_channel', 'Sign-in & account', 'Nothing to sign out of', 'channels',
   "You're not signed in on this chat, so there's nothing to sign out of.")
# WooCommerce: the store stopped accepting this chat's sign-in (the account
# was removed, or the store's MiraQ plugin was set up again).
_m('signin.ended_channel', 'Sign-in & account', 'Sign-in has ended', 'channels',
   "Your sign-in on this chat has ended, so I couldn't load your account. Ask again, for example “show my orders”, and I'll send a new sign-in link.")
_m('account.cant_change', 'Sign-in & account', "Can't change account details", 'all',
   "I can't change your account details from chat. You can update them yourself on the store under My Account → Addresses (billing and delivery) or My Account → Account details (name and email).")
_m('account.cant_change_links', 'Sign-in & account', "Can't change account details (with links)", 'all',
   "I can't change your account details from chat, but you can update them yourself in your account:\n\n- [Edit your addresses]({address_url}) — billing and delivery\n- [Edit your name and email]({account_url})")
_m('account.on_file', 'Sign-in & account', 'Account details on file (heading)', 'all',
   "Here's what I have on file:")
_m('account.use_address', 'Sign-in & account', 'Use this address for shipping?', 'website',
   'I noticed an address — **{address}**. Would you like to use it for shipping?')

# ── Store info ────────────────────────────────────────────────────────────────
_m('docs.faq_says', 'Store info', 'Answer from the FAQ', 'all',
   "Here's the answer from the store's FAQ:")
_m('docs.store_says', 'Store info', 'Answer from a store page', 'all',
   "Here's what the store's {page} says:")
_m('docs.says', 'Store info', 'Answer from a document', 'all',
   "Here's what the {page} says:")
_m('docs.read_more', 'Store info', 'Read more link', 'all',
   'Read more: [{site}]({link})')
_m('docs.menu', 'Store info', 'Page covers several topics', 'all',
   'The {page} covers several topics. Which part would you like to see?')
_m('docs.menu_paged', 'Store info', 'Page covers many topics (paged)', 'all',
   'The {page} covers {total} topics ({first}–{last} shown). Which part would you like to see?')
_m('docs.menu_more', 'Store info', 'More topics (next pages)', 'all',
   'More topics in the {page} ({first}–{last} of {total}):')
_m('docs.not_found', 'Store info', "No answer in the store's pages", 'all',
   "I couldn't find an answer to that in the store's information pages. Our team can help you with it directly.")
_m('docs.page_or_products', 'Store info', 'Answer from page or show products?', 'all',
   'I can answer that from the {page}, or show you matching products. Which would you like?')

# ── Human support ─────────────────────────────────────────────────────────────
_m('support.unavailable', 'Human support', "Can't connect to a person", 'all',
   "I'm not able to connect you to a person from here right now. If you can tell me a bit more about what you're after, I'll try again.")
_m('support.whatsapp_link', 'Human support', 'Talk to the team on WhatsApp', 'all',
   "Sure — you can talk to our team on WhatsApp here:\n\n[Chat with us on WhatsApp]({link})\n\nSend the message that opens up and someone will pick it up. I'll keep everything here as it is in case you want to come back.")
_m('support.resume', 'Human support', 'Back after asking for a person', 'all',
   "No problem — I'm still here. What would you like to do?")
_m('support.transfer_channel', 'Human support', 'Transferring to the team (Instagram)', 'channels',
   'Got it, transferring you to our human support team{for_handle}. A human agent will reply to you here in this same {channel} chat shortly.')
_m('support.more_details_channel', 'Human support', 'Support page link after the transfer', 'channels',
   'For additional support details, you can also visit: {url}')

# ── Not available on this store ───────────────────────────────────────────────
_m('unsupported.default', 'Not available on this store', "Can't help with that yet", 'all',
   "Sorry — I can't help with that on this store just yet. I can search the catalogue, help you with your cart and checkout, and look up your orders.")
_m('unsupported.discounts', 'Not available on this store', 'Discount list', 'all',
   "I can't pull up the full list of discounted products on this store. I can still search the catalogue for you, and any active discount will be applied at checkout.")
_m('unsupported.clearance', 'Not available on this store', 'Clearance items', 'all',
   "I can't browse clearance items on this store. I can search the catalogue for something specific though.")
_m('unsupported.promotions', 'Not available on this store', 'Promotions', 'all',
   "I can't list current promotions on this store. Any active offer will still apply at checkout.")
_m('unsupported.update_account', 'Not available on this store', 'Update account details', 'all',
   "I can't update your account details from chat on this store. You can change them in your account settings, and you'll be able to enter or edit your delivery address during checkout.")
_m('unsupported.account_details', 'Not available on this store', 'Account details', 'all',
   "I can't pull up your account details on this store. You'll find them in your account settings.")
_m('unsupported.product_types', 'Not available on this store', 'Product types', 'all',
   "I can't list product types on this store, but I can show you the categories or search for something specific.")
_m('unsupported.order_for_others', 'Not available on this store', 'Ordering for other people', 'all',
   "Ordering on behalf of other people isn't available on this store. I can add several products to your own cart in one message though — just list what you'd like.")

# ── Instagram & WhatsApp lines ────────────────────────────────────────────────
_m('channel.options_prompt', 'Instagram & WhatsApp lines', 'Above the options', 'channels',
   'What would you like to do next?')
_m('channel.link_prompt', 'Instagram & WhatsApp lines', 'Above a link button', 'whatsapp',
   'Tap below to continue.')
_m('channel.catalog_pick', 'Instagram & WhatsApp lines', 'Under the category list', 'channels',
   'Pick one below, or send a name from the list.')
_m('channel.open_link', 'Instagram & WhatsApp lines', 'Before a link button', 'channels',
   'Tap below to open it.')
_m('channel.best_sellers_period', 'Instagram & WhatsApp lines', 'Best sellers heading (with period)', 'channels',
   '**Best sellers by collection ({period})**')
_m('channel.best_sellers', 'Instagram & WhatsApp lines', 'Best sellers heading', 'channels',
   '**Best sellers by collection**')