"""
handlers/order_handler.py — Steps 3.5, 3.6: Order handling.

Step 3.5  — REORDER: put the last order's line items back in the shopper's cart
            (WooCommerce, Store API in the browser) or hand Shopify a checkout
            link. The backend never creates the order.
Step 3.6  — QUICK_ORDER/ORDER_ITEM/PLACE_ORDER: create order from matched product.

Each public function returns a Flask response or None to fall through.
"""

import time

from flask import jsonify

from app_config import (
    DEFAULT_PER_PAGE,
    DEFAULT_ORDER_PER_PAGE,
)

from models import Intent, WooAPICall
from woo_client import woo_client
from formatters import format_product
from conversation_flow import FlowState
from chat_logger import get_logger, sanitize_log_string
from handlers.chat_utils import (
    default_pagination,
    build_variant_prompt,
    _get_safe_options,
)
from ecommerce import endpoints
from platform_config import current_backend
logger = get_logger("miraq_chat")

# Products per reorder stock-check request; the search endpoint's page limit.
_STOCK_CHECK_BATCH = 100

def handle_historical_search(intent, entities, order_data, customer_id, session_id, page, start_time):
    """Step 3.5c: Filter past orders by specific attributes or tags."""
    if intent != Intent.HISTORICAL_SEARCH:
        return None

    if not customer_id:
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": "I'd love to check your past orders! 🔍\n\nPlease log in to view your history.",
            "intent": intent.value,
            "products": [],
            "suggestions": ["Show all products"],
            "session_id": session_id,
            "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
            "pagination": default_pagination(page),
            "flow_state": FlowState.IDLE.value,
        }), 200

    # If they asked for a specific order ID, filter the order_data list!
    specific_order_id = getattr(entities, 'order_id', None)
    if specific_order_id:
        order_data = [o for o in order_data if str(o.get('id')) == str(specific_order_id) or str(o.get('number')) == str(specific_order_id)]
        
        if not order_data:
            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": f"I couldn't find order #{specific_order_id} in your recent history. Please check the order number and try again!",
                "intent": intent.value,
                "products": [],
                "suggestions": ["Show my orders", "Browse products"],
                "session_id": session_id,
                "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
                "pagination": default_pagination(page),
                "flow_state": FlowState.IDLE.value,
            }), 200

    # Existing limit logic (only applies if they DIDN'T provide a specific order ID)
    limit = getattr(entities, 'order_count', None)
    if limit and not specific_order_id:
        order_data = order_data[:limit]

    past_product_ids = []
    ordered_variations = {}
    for o in order_data:
        for item in o.get("line_items", []):
            pid = item.get("product_id")
            vid = item.get("variation_id")
            if pid:
                past_product_ids.append(pid)
                if vid:
                    ordered_variations[pid] = vid

    if not past_product_ids:
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": "It looks like you don't have any past orders yet. Try searching for a specific style or color!",
            "intent": intent.value,
            "products": [],
            "suggestions": ["Browse categories", "Show all products"],
            "session_id": session_id,
            "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
            "pagination": default_pagination(page),
            "flow_state": FlowState.IDLE.value,
        }), 200

    from api_builder import build_advanced_filter_call as _build_advanced_filter_call
    from api_builder.store_helpers import attr_slug_for_label as _attr_slug_for_label
    
    # 1. Fetch ONLY the exact past purchases matching the criteria
    attr_filters = {
        _attr_slug_for_label(label): val 
        for label, val in entities.attributes.items() 
        if _attr_slug_for_label(label) and val
    }

    seed_call = _build_advanced_filter_call(
        product_id=entities.product_id,
        search_term=entities.product_name if not entities.product_id else None,
        attributes=attr_filters if attr_filters else None,
        tags=list(entities.tag_slugs) if entities.tag_slugs else None,
        or_pairs=list(entities.attr_tag_or_pairs) if entities.attr_tag_or_pairs else None,
        page=page, 
        per_page=DEFAULT_PER_PAGE,
        description="Filter past orders"
    )
    
    # Safely intersect IDs instead of overwriting!
    existing_ids = seed_call.body.get("ids", [])
    if existing_ids:
        # User asked for a specific product ID
        valid_ids = list(set(existing_ids) & set(past_product_ids))
        if not valid_ids:
            elapsed = time.time() - start_time
            p_name = entities.product_name or "that product"
            return jsonify({
                "success": True,
                "bot_message": f"No, I don't see **{p_name}** in your recent order history. 😕",
                "intent": intent.value,
                "products": [],
                "suggestions": [f"Order {p_name}" if entities.product_name else "Browse products", "Show my orders"],
                "session_id": session_id,
                "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
                "pagination": default_pagination(page),
                "flow_state": FlowState.IDLE.value,
            }), 200
        seed_call.body["ids"] = valid_ids
    else:
        # No specific product ID requested, search within all past purchases
        seed_call.body["ids"] = list(set(past_product_ids))

    seed_resp = woo_client.execute(seed_call)
    
    seed_products = []
    _sd = {}
    if seed_resp.get("success"):
        _sd = seed_resp.get("data", {})
        seed_products = _sd.get("products", []) if isinstance(_sd, dict) else (_sd if isinstance(_sd, list) else [])

    if not seed_products:
        filter_parts = []
        if entities.product_name: filter_parts.append(entities.product_name)
        filter_parts.extend(entities.tag_slugs)
        filter_parts.extend(list(entities.attributes.values()))
        filter_str = " ".join(filter_parts).replace("-", " ") or "that description"
        
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": f"No, I don't see any past purchases matching **{filter_str}**. 😕\n\nTry searching our full catalog!",
            "intent": intent.value,
            "products": [],
            "suggestions": ["Show all products"],
            "session_id": session_id,
            "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
            "pagination": default_pagination(page),
            "flow_state": FlowState.IDLE.value,
        }), 200
        
    from formatters import format_product, format_custom_product
    formatted_products = []
    purchased_items_text = []

    for p in seed_products:
        if "featured_image" in p:
            fp = format_custom_product(p)
        else:
            fp = format_product(p)
            
        pid = p.get("id")
        ordered_vid = ordered_variations.get(pid)
        
        var_suffix = ""
        if ordered_vid and p.get("variations"):
            for var in p["variations"]:
                if var.get("id") == ordered_vid:
                    # Extract the variation attributes (e.g., "Charcoal / 12x24")
                    var_attrs = var.get("attributes", {})
                    if isinstance(var_attrs, dict):
                        var_suffix = " / ".join(str(v) for v in var_attrs.values() if v)
                    elif isinstance(var_attrs, list):
                        var_suffix = " / ".join(str(a.get("option", "")) for a in var_attrs if isinstance(a, dict) and a.get("option"))
                    break
        
        product_name = fp.get('name', 'Product')
        if var_suffix:
            purchased_items_text.append(f"• {product_name} ({var_suffix})")
        else:
            purchased_items_text.append(f"• {product_name}")
            
        formatted_products.append(fp)
        
    formatted_products = [p for p in formatted_products if p.get("name")]

    _filtered_on_product = bool(entities.product_id or entities.product_name)
    _filtered_on_attrs = bool(
        entities.tag_slugs or entities.attributes or entities.attr_tag_or_pairs
    )

    # Dynamic Yes/No conversational response
    if specific_order_id:
        bot_message = f"Here are the products from order **#{specific_order_id}**! 📦\n\n"
    elif _filtered_on_product:
        p_name = entities.product_name or "that product"
        bot_message = f"Yes, you have ordered **{p_name}** before! Here are the details of your past purchase(s): 🎯\n\n"
    elif _filtered_on_attrs:
        filter_str = " ".join(entities.tag_slugs + list(entities.attributes.values())).replace("-", " ") or "that description"
        bot_message = f"Here are your previous purchases matching **{filter_str}**! 🎯\n\n"
    else:
        bot_message = "Here are your recent purchases: 🎯\n\n"
        
    if purchased_items_text:
        bot_message += "You specifically ordered:\n" + "\n".join(purchased_items_text) + "\n\n"

    from response_generator import generate_suggestions
    suggestions = generate_suggestions(intent, entities, formatted_products)
    
    total_pages_calc = _sd.get("pages", 1) if isinstance(_sd, dict) else 1
    
    pagination = {
        "page": page,
        "per_page": DEFAULT_PER_PAGE,
        "total_pages": total_pages_calc,
        "total_items": _sd.get("total", len(formatted_products)) if isinstance(_sd, dict) else len(formatted_products),
        "has_more": page < total_pages_calc
    }

    elapsed = time.time() - start_time
    logger.info(f"Step 10: Response sent | intent={intent.value} | products_count={len(formatted_products)} | response_time_ms={round(elapsed * 1000)} | flow_state=idle")

    return jsonify({
        "success": True,
        "bot_message": bot_message,
        "intent": intent.value,
        "products": formatted_products,
        "actions": [],
        "suggestions": suggestions,
        "session_id": session_id,
        "metadata": {
            "flow_state": FlowState.IDLE.value, 
            "response_time_ms": round(elapsed * 1000)
        },
        "pagination": pagination,
        "flow_state": FlowState.IDLE.value,
    }), 200
    
def handle_reorder(intent, entities, order_data, customer_id, session_id, page, start_time):
    """Step 3.5: Reorder the last order's line items (Woo: cart, Shopify: checkout link)."""
    if intent != Intent.REORDER:
        return None

    # INTERCEPT: If they didn't provide an order ID and didn't explicitly say "last order"
    if not entities.order_id and not getattr(entities, 'explicit_last_order', False):
        elapsed = time.time() - start_time
        bot_msg = "Which order would you like to reorder? 🔄\n\nPlease provide the order number (e.g., #12345), or simply say 'my last order'."
        
        return jsonify({
            "success": True,
            "bot_message": bot_msg,
            "intent": "guided_flow",
            "products": [],
            "suggestions": ["My last order", "Cancel"],
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.AWAITING_REORDER_ID.value,
                "response_time_ms": round(elapsed * 1000)
            },
            "flow_state": FlowState.AWAITING_REORDER_ID.value,
            "pagination": default_pagination(page)
        }), 200

    # ─── Standard Reorder Logic ───
    if not order_data:
        return None

    source_order = order_data[0]
    
    logger.debug(f"[DEBUG] source_order keys: {list(source_order.keys())}")
        
    # Security check to ensure they own the order they are trying to reorder!
    def _extract_id(val) -> str:
        return str(val).split("/")[-1] if val else ""

    if _extract_id(source_order.get("customer_id")) != _extract_id(customer_id):
        logger.warning(f"Step 3.5: Reorder failed | Unauthorized access attempt for order #{source_order.get('id')}")
        return None

    source_line_items = source_order.get("line_items", [])
    logger.info(f"Step 3.5: Reorder attempt | source_order_id={source_order.get('id')} | line_items_count={len(source_line_items)}")

    if not (source_line_items and customer_id):
        return None

    # Check Stock Status Before Reordering!
    product_ids = [item["product_id"] for item in source_line_items if item.get("product_id")]


    out_of_stock_items = []

    if product_ids and current_backend()== "shopify":
        # Shopify has no check_stock endpoint wired, but the store loader
        # already holds availableForSale for every variant in memory — so the
        # same protection the Woo path gets costs nothing here. Without this,
        # Shopify reorders of sold-out items went through silently.
        # Availability is keyed by variant where the line item has one
        # (variant-level stock is authoritative); otherwise any in-stock
        # variant keeps the product orderable.
        try:
            from store_registry import get_store_loader
            _loader = get_store_loader()
            _avail = {}
            for _p in (getattr(_loader, "products", None) or []):
                _p_gid = _p.get("_shopify_gid") or _p.get("id")
                _p_any = False
                for _v in (_p.get("variations") or []):
                    _v_gid = _v.get("_shopify_gid") or _v.get("id")
                    _v_in  = bool(_v.get("in_stock"))
                    if _v_gid:
                        _avail[str(_v_gid)] = _v_in
                    _p_any = _p_any or _v_in
                if _p_gid:
                    _avail[str(_p_gid)] = _p_any

            for item in source_line_items:
                _check_id = item.get("variation_id") or item.get("product_id")
                # Unknown ids (e.g. a product deleted since the order) are
                # NOT treated as out of stock — Shopify re-validates at
                # checkout, and blocking on a cache miss would be worse UX
                # than letting the order attempt proceed.
                if _avail.get(str(_check_id)) is False:
                    out_of_stock_items.append(item.get("name", "An item"))
        except Exception as _stock_exc:
            logger.warning(
                f"Step 3.5: Shopify availability check skipped | error={_stock_exc}"
            )

    if product_ids and current_backend()!= "shopify":
        # The search endpoint returns at most 100 products per request, so
        # large orders are checked in batches; every item is still checked.
        unique_ids = list(dict.fromkeys(product_ids))
        stock_map = {}
        any_success = False
        for start in range(0, len(unique_ids), _STOCK_CHECK_BATCH):
            stock_call = endpoints.check_stock(
                product_ids=unique_ids[start:start + _STOCK_CHECK_BATCH],
                description="Check stock status for reorder items",
            )
            stock_resp = woo_client.execute(stock_call)
            if not stock_resp.get("success"):
                continue
            any_success = True
            data = stock_resp.get("data", {})
            current_products = data.get("products", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

            # Map product AND variation IDs to their current live stock status
            for p in current_products:
                stock_map[p["id"]] = p.get("stock_status", "instock")
                for var in p.get("variations", []):
                    stock_map[var["id"]] = var.get("stock_status", "instock")

        if any_success:
            # Check every item in the past order against the live stock map
            for item in source_line_items:
                check_id = item.get("variation_id") or item.get("product_id")
                if stock_map.get(check_id) == "outofstock":
                    out_of_stock_items.append(item.get("name", "An item"))
                    
    # Shared by both backends: Woo fills out_of_stock_items from the live
    # check_stock call above, Shopify from the in-memory availability map.
    if out_of_stock_items:
        if start_time is None:
            start_time = time.time()

        elapsed = time.time() - start_time
        oos_names = ", ".join(out_of_stock_items)

        # Block the order and notify the user!
        return jsonify({
            "success": True,
            "bot_message": f"I'm sorry, but I cannot duplicate this order because the following items are currently out of stock: **{oos_names}**.",
            "intent": intent.value,
            "products": [],
            "suggestions": ["Show my orders", "Browse products", "Cancel"],
            "session_id": session_id,
            "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
            "flow_state": FlowState.IDLE.value,
            "pagination": default_pagination(page)
        }), 200


    # ─── Standard Reorder Logic (Only executes if everything is in stock) ───
    if not any(item.get("product_id") for item in source_line_items):
        return None

    if current_backend()== "shopify":
        # Shopify: never create the order here. The App Store forbids apps
        # that bypass Shopify checkout, so the reorder is a cart link that
        # opens Shopify's checkout with the same items; Shopify creates the
        # order when the customer pays, and /events/order-paid reports it
        # back into this chat via the session attribute on the link.
        from api_builder.shopify_orders_executor import build_reorder_checkout_url
        items = [i for i in source_line_items if i.get("product_id")]
        checkout_url = build_reorder_checkout_url(items, session_id=session_id)
        elapsed = time.time() - (start_time or time.time())
        item_lines = "\n".join(f"  • {i.get('name','Item')} × {i.get('quantity',1)}" for i in items)
        source_ref = source_order.get("number") or source_order.get("id")
        if checkout_url:
            logger.info(f"Step 3.5: Shopify reorder checkout link built | source_order={source_ref} | items={len(items)}")
            bot_message = (
                f"🛒 **Your reorder is ready** (items from order #{source_ref})\n\n"
                f"{item_lines}\n\n"
                f"[Continue to checkout]({checkout_url}) to review your order and pay "
                f"on the store's secure checkout."
            )
            suggestions = ["Show my orders", "Browse products"]
        else:
            logger.warning(f"Step 3.5: Shopify reorder — no variant IDs for a checkout link | source_order={source_ref}")
            bot_message = (
                f"🔄 **Items identified** (from order #{source_ref})\n\n"
                f"{item_lines}\n\n"
                "⚠️ I couldn't prepare a checkout link for these items. You can add them "
                "to your cart from the store, or contact support."
            )
            suggestions = ["Show my orders", "Browse products", "Contact support"]
        return jsonify({
            "success": True,
            "bot_message": bot_message,
            "intent": intent.value,
            "products": [],
            "suggestions": suggestions,
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.IDLE.value,
                "response_time_ms": round(elapsed * 1000),
                **({"checkout_url": checkout_url} if checkout_url else {}),
            },
            "flow_state": FlowState.IDLE.value,
            "pagination": default_pagination(page),
        }), 200

    # WooCommerce: the items go back into the shopper's own cart through the
    # Store API in their browser. The backend never creates the order.
    return _reorder_via_cart(
        intent, source_order, source_line_items, session_id, page, start_time,
    )

def _saved_variation(item, product_id, store_loader):
    """
    The options recorded on an old order line, as Store API variation pairs
    ([{"attribute": "pa_colors", "value": "red"}]), or None.

    WooCommerce stores each chosen option on the order line as meta_data
    (key = attribute taxonomy, value = term slug), including options left as
    "Any" on the variation. The Store API needs a value for EVERY attribute
    the parent product varies on, so this returns pairs only when the order
    covers all of them; otherwise None and the caller uses the variation
    lookup instead. Never guesses a value.
    """
    pairs = {}
    for meta in item.get("meta_data") or []:
        if not isinstance(meta, dict):
            continue
        key = str(meta.get("key") or "").strip()
        value = meta.get("value")
        if not key or key.startswith("_") or not isinstance(value, str) or not value.strip():
            continue
        pairs[key] = value.strip()
    if not pairs:
        return None
    try:
        required = endpoints.product_variation_taxonomies(product_id, store_loader)
    except Exception:
        required = None
    if not required or not set(required) <= set(pairs):
        return None
    return [{"attribute": tax, "value": pairs[tax]} for tax in sorted(required)]


def _reorder_via_cart(intent, source_order, source_line_items, session_id, page, start_time):
    """
    WooCommerce reorder without a write: return one ADD_TO_CART action per line
    of the previous order, then open the cart so the shopper can review it and
    check out. The browser adds the items through the Store API with the
    shopper's own cart session, so the backend needs no write access and no
    order exists until the shopper pays.

    A line whose variation cannot be rebuilt into the attributes the Store API
    demands is NOT added: it is named in the reply instead, because adding it
    blind would either fail in the browser with nothing in our log or put the
    wrong variant in the cart.

    A channel chat (Instagram, WhatsApp) has no browser cart. When the store's
    plugin builds carts from links (channels/cart.py, plugin 1.0.18+), the same
    lines go into its cart link instead and the shopper gets a "Review and pay
    at checkout" button, as on Shopify. Otherwise the reply says reorder needs
    the website.
    """
    from store_registry import get_store_loader
    from ecommerce.cart_actions import build_cart_add_action, UNRESOLVED_VARIANT
    from core.actions import build_add_to_cart, build_open_cart_panel
    from identity import current_identity

    source_ref = source_order.get("number") or source_order.get("id")
    elapsed_ms = lambda: round((time.time() - (start_time or time.time())) * 1000)

    def _reply(bot_message, suggestions, actions=None, extra=None):
        return jsonify({
            "success": True,
            "bot_message": bot_message,
            "intent": intent.value,
            "products": [],
            "suggestions": suggestions,
            "actions": actions or [],
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.IDLE.value,
                "response_time_ms": elapsed_ms(),
                **(extra or {}),
            },
            "flow_state": FlowState.IDLE.value,
            "pagination": default_pagination(page),
        }), 200

    # A cart lives in a browser. A channel chat (Instagram, WhatsApp) has none:
    # without the plugin's cart link the adds would go nowhere while the reply
    # claimed otherwise.
    from flask import g
    from channels import cart as cart_mod
    channel_site = ""
    if current_identity().source == "channel":
        channel_site = cart_mod.woo_cart_base(g.__dict__.get("tenant"))
        if not channel_site:
            logger.info(f"Step 3.5: Woo reorder from a channel — no browser cart | source_order={source_ref}")
            return _reply(
                "I can only put a reorder in your cart from the store's website. "
                "Please open the store and ask me again there.",
                ["Show my orders", "Browse products"],
            )

    store_loader = get_store_loader()
    actions, added, failed = [], [], []

    for item in source_line_items:
        product_id = item.get("product_id")
        if not product_id:
            continue
        name = item.get("name") or "Item"
        try:
            qty = max(1, int(item.get("quantity") or 1))
        except (TypeError, ValueError):
            qty = 1
        variation_id = item.get("variation_id") or None

        # First choice: the options the customer actually picked, as recorded
        # on the old order. This covers "Any" attributes (which the variation
        # itself does not store) and needs no per-line store call.
        saved = _saved_variation(item, product_id, store_loader) if variation_id else None
        if saved:
            action, err = build_add_to_cart(
                product_id=product_id,
                quantity=qty,
                name=name,
                variation_id=variation_id,
                variation=saved,
                suppress_result=True,
            ), None
        else:
            action, err = build_cart_add_action(
                product_id=product_id,
                quantity=qty,
                name=name,
                variation_id=variation_id,
                resolved_attrs={},
                store_loader=store_loader,
                # The variation fetch is what turns "variation 123" into the
                # attribute/value pairs the Store API requires.
                build_variation_payload=True,
                # The reply below itemises everything; a per-line confirmation from
                # the widget would repeat it. Failures are still reported by the widget.
                suppress_result=True,
            )

            # A variation that came back with no attributes (variation deleted since
            # the order, or the fetch failed) would be refused by the Store API.
            if action is not None and variation_id and not action["payload"].get("variation"):
                action, err = None, UNRESOLVED_VARIANT

        if action is None:
            logger.warning(
                f"Step 3.5: Woo reorder line skipped | source_order={source_ref} | "
                f"product_id={product_id} | variation_id={variation_id} | reason={err}"
            )
            failed.append(name)
            continue

        actions.append(action)
        added.append(f"  • {name} × {qty}")

    if not actions:
        logger.warning(f"Step 3.5: Woo reorder produced no addable lines | source_order={source_ref}")
        return _reply(
            f"🔄 I couldn't add the items from order #{source_ref} to your cart "
            f"({', '.join(failed)}). Search for them and pick the options you want.",
            ["Show my orders", "Browse products", "Contact support"],
        )

    if channel_site:
        return _reorder_link_reply(_reply, actions, added, failed, source_ref, channel_site, cart_mod)

    bot_message = (
        f"🛒 **Reorder added to your cart** (items from order #{source_ref})\n\n"
        + "\n".join(added)
    )
    if failed:
        bot_message += (
            f"\n\nI couldn't add {', '.join(failed)}. The options on that item "
            "need to be picked again, so search for it and choose the one you want."
        )
    bot_message += "\n\nReview your cart, then check out when you're ready."

    actions.append(build_open_cart_panel())
    logger.info(
        f"Step 3.5: Woo reorder → cart actions | source_order={source_ref} | "
        f"added={len(added)} | skipped={len(failed)}"
    )
    return _reply(
        bot_message,
        ["Checkout", "Show my orders", "Browse products"],
        actions=actions,
        extra={"reorder_source_order": source_ref, "reorder_mode": "cart"},
    )


def _reorder_link_reply(_reply, actions, added, failed, source_ref, site_url, cart_mod):
    """Channel reorder, WooCommerce: the lines in one plugin cart link that opens checkout."""
    lines = []
    _, too_many = cart_mod.add_woo_lines(lines, actions)
    url = cart_mod.woo_cart_url(site_url, lines, checkout=True)
    if not url:
        logger.warning(f"Step 3.5: Woo channel reorder link too long | source_order={source_ref} | lines={len(lines)}")
        return _reply(
            f"🔄 Order #{source_ref} has too many items to reorder from this chat. "
            "Please reorder it on the store's website.",
            ["Show my orders", "Browse products"],
        )
    bot_message = f"🛒 **Reorder ready** (items from order #{source_ref})\n\n" + "\n".join(added)
    skipped = list(failed) + list(too_many)
    if skipped:
        bot_message += (
            f"\n\nI couldn't include {', '.join(skipped)}. The options on that item "
            "need to be picked again, so search for it and choose the one you want."
        )
    bot_message += f"\n\n{cart_mod.CHECKOUT_TEXT}"
    logger.info(f"Step 3.5: Woo channel reorder → cart link | source_order={source_ref} | "
                f"lines={len(lines)} | skipped={len(skipped)}")
    return _reply(
        bot_message,
        ["Show my orders", "Browse products"],
        extra={"reorder_source_order": source_ref, "reorder_mode": "link", "checkout_url": url},
    )


def handle_order_status(intent, entities, order_data, customer_id, session_id, page, start_time,
                        role=None):
    """Step 3.5d: Handle ORDER_STATUS/ORDER_TRACKING when no specific order ID was given.

    When the user asks about an order without providing a number, api_builder
    falls back to list_cs_orders (filtered by date if available). chat.py may
    further narrow the result by lookup_email (a rep asking about the order they
    sent to a specific recipient). This handler interprets the resulting list:
      - 0 results → clear no-match message, naming the email/period searched
      - 1 result  → return None so _build_final_response calls format_order_detail
      - 2+ results → tappable order cards (tap re-enters as "show me order #N"
                     and resolves to a single detail)
    """
    if intent not in (Intent.ORDER_STATUS, Intent.ORDER_TRACKING):
        return None
    # Specific order_id was present — the direct fetch already ran (this is also
    # the path taken when the user taps an order card, which re-enters as
    # "show me order #N"). Let _build_final_response call format_order_detail.
    if getattr(entities, "order_id", None):
        return None

    elapsed      = time.time() - start_time
    lookup_email = getattr(entities, "lookup_email", None)
    date_after   = getattr(entities, "date_after", None)

    # Build the human-readable period phrase once (exception-safe helper).
    period = None
    if date_after:
        from response_generator import _describe_date_period
        period = _describe_date_period(date_after)

    # ── 0 results ──────────────────────────────────────────────────────────
    # Name the email and/or period so the message reflects what was actually
    # searched — "no orders for X from the last week", not a generic miss.
    if not order_data:
        if lookup_email and period:
            msg = f"I couldn't find any orders for **{lookup_email}** from {period}."
        elif lookup_email:
            msg = f"I couldn't find any orders for **{lookup_email}**."
        elif period:
            msg = f"I couldn't find any orders from {period}."
        else:
            msg = "I couldn't find any recent orders on your account."
        return jsonify({
            "success": True,
            "bot_message": msg,
            "intent": intent.value,
            "products": [],
            "suggestions": ["Show my recent orders", "Browse products"],
            "session_id": session_id,
            "metadata": {"flow_state": FlowState.IDLE.value, "response_time_ms": round(elapsed * 1000)},
            "pagination": default_pagination(page),
            "flow_state": FlowState.IDLE.value,
        }), 200

    # ── 1 result ───────────────────────────────────────────────────────────
    # Single match — fall through to _build_final_response which will call
    # format_order_detail(order_data[0]) for ORDER_STATUS/TRACKING.
    if len(order_data) == 1:
        return None

    # ── 2+ results ─────────────────────────────────────────────────────────
    # Present tappable order cards and hand the chat back to IDLE, the same as
    # order history does. Tapping a card sends "show me order #N", which goes
    # through the normal pipeline (extract_order_id -> fetch_order). This used
    # to set AWAITING_ORDER_DETAIL, an order-flow state that conversation_flow
    # has no handler for, so chat.py's mid-flow guard answered EVERY next
    # message (card taps included) with "Please complete the current step" +
    # a lone Cancel chip.
    # (Bot text is suppressed by the frontend when order cards render; the copy
    # below is an accessibility/fallback string only.)
    if lookup_email and period:
        bot_msg = f"I found {len(order_data)} orders for **{lookup_email}** from {period}. Tap one to see its status."
    elif lookup_email:
        bot_msg = f"I found {len(order_data)} orders for **{lookup_email}**. Tap one to see its status."
    elif period:
        bot_msg = f"I found {len(order_data)} orders from {period}. Tap one to see its status."
    else:
        bot_msg = f"I found {len(order_data)} recent orders. Tap one to see its status."

    from handlers.chat_utils import format_order_for_frontend
    return jsonify({
        "success": True,
        "bot_message": bot_msg,
        "intent": intent.value,
        "products": [],
        "orders": [format_order_for_frontend(o) for o in order_data],
        # Cancel leaves the picker; in IDLE it hits the bare-exit reset in
        # chat.py ("No problem - I've cleared that...").
        "suggestions": ["Cancel"],
        "session_id": session_id,
        "metadata": {
            "flow_state": FlowState.IDLE.value,
            "response_time_ms": round(elapsed * 1000),
        },
        "pagination": default_pagination(page),
        "flow_state": FlowState.IDLE.value,
    }), 200


def handle_quick_order(
    intent,
    entities,
    all_products_raw,
    last_product_ctx,
    customer_id,
    session_id,
    page,
    start_time,
    order_create_intents,
):
    """Step 3.6: Resolve product and proceed to shipping for QUICK_ORDER / ORDER_ITEM / PLACE_ORDER."""
    if not (intent in (Intent.QUICK_ORDER, Intent.ORDER_ITEM, Intent.PLACE_ORDER) and customer_id and entities.quantity):
        return None

    _order_product_id = None
    _order_product_name = None
    _order_product_raw = None

    _parent_products_raw = [p for p in all_products_raw if not p.get("parent_id")]
    _prefetched_variations = [p for p in all_products_raw if p.get("parent_id")]

    if _parent_products_raw:
        _p = _parent_products_raw[0]
        _order_product_id = _p.get("id")
        _order_product_name = _p.get("name", str(_order_product_id))
        _order_product_raw = _p
        logger.info(f"Step 3.6: Using all_products_raw → product_id={_order_product_id}, product_name=\"{sanitize_log_string(_order_product_name)}\"")
    elif last_product_ctx and last_product_ctx.get("id"):
        _order_product_id = last_product_ctx["id"]
        _order_product_name = last_product_ctx.get("name", str(last_product_ctx["id"]))
        logger.info(f"Step 3.6: Using last_product_ctx → product_id={_order_product_id}, product_name=\"{sanitize_log_string(_order_product_name)}\"")
        _injected = {
            "id": _order_product_id,
            "name": _order_product_name,
            "price": "", "regular_price": "", "sale_price": "",
            "slug": "", "sku": "", "permalink": "",
            "on_sale": False, "stock_status": "instock",
            "total_sales": 0, "description": "", "short_description": "",
            "images": [], "categories": [], "tags": [], "attributes": [],
            "variations": [], "type": "simple",
            "average_rating": "0.00", "rating_count": 0,
            "weight": "", "dimensions": {"length": "", "width": "", "height": ""},
        }
        all_products_raw.append(_injected)
        _order_product_raw = _injected
        logger.info(f"Step 3.6: Injected minimal product dict into all_products_raw (count={len(all_products_raw)})")
    else:
        logger.warning("Step 3.6: No product found to order (all_products_raw empty, no last_product_ctx)")

    if not _order_product_id:
        logger.warning("Step 3.6: Skipped order creation (no product_id resolved)")
        return None
    
    # ── OUT OF STOCK INTERCEPT ──
    _is_shopify = bool(_order_product_raw.get("_shopify_gid"))
    _out_of_stock = (
        (not _order_product_raw.get("in_stock"))   # Shopify: trust in_stock boolean
        if _is_shopify
        else _order_product_raw.get("stock_status") == "outofstock"  # WooCommerce: unchanged
    )
    if _order_product_raw and _out_of_stock:
        elapsed = time.time() - start_time
        from formatters import format_product
        return jsonify({
            "success": True,
            "bot_message": f"I'm so sorry, but **{_order_product_name}** is currently out of stock!",
            "intent": intent.value,
            "products": [format_product(_order_product_raw)],
            "suggestions": ["Show similar products", "Browse categories"],
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.IDLE.value,
                "response_time_ms": round(elapsed * 1000),
            },
            "flow_state": FlowState.IDLE.value,
            "pagination": default_pagination(page),
        }), 200

    _order_variation_id = entities.variation_id

    _order_variation_id = entities.variation_id
    _product_type = (_order_product_raw or {}).get("type", "simple")

    if _product_type == "variable":
        has_attrs = bool(entities.attributes)

        if not _order_variation_id and not has_attrs:
            logger.info(f"Step 3.6: Variable product with no variant info | product_id={_order_product_id}")
            prompt_msg = build_variant_prompt(_order_product_raw or {}, _order_product_name, getattr(entities, 'attributes', {}))

            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": prompt_msg,
                "intent": intent.value,
                "products": [format_product(_order_product_raw)] if _order_product_raw else [],
                "suggestions": [],
                "session_id": session_id,
                "metadata": {
                    "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                    "pending_product_id": _order_product_id,
                    "pending_product_name": _order_product_name,
                    "pending_quantity": entities.quantity,
                    "resolved_attributes": getattr(entities, 'attributes', {}),
                    "response_time_ms": round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                "pagination": default_pagination(page),
            }), 200

        elif not _order_variation_id and has_attrs:
            logger.info(f"Step 3.6: Variable product with attributes, resolving variation | product_id={_order_product_id}")
            from formatters import _filter_variations_by_entities

            if _prefetched_variations:
                all_variations = _prefetched_variations
                logger.info(f"Step 3.6: Using {len(all_variations)} pre-fetched variations")
            else:
                var_call = endpoints.list_variants(
                    product_id=_order_product_id,
                    per_page=100,
                    status="publish",
                    description=f"Fetch variations for order resolution of '{_order_product_name}'",
                )
                var_resp = woo_client.execute(var_call)
                all_variations = var_resp.get("data", []) if var_resp.get("success") else []

            if all_variations:
                from handlers.chat_utils import resolve_self_contained_variation

                # Chip Card: the suppressed axes are not applicable, so resolve
                # the variation directly instead of prompting. See
                # resolve_self_contained_variation for the two cases it covers.
                _sc_vid, _sc_attrs = resolve_self_contained_variation(
                    all_variations, entities.attributes
                )
                if _sc_vid:
                    _order_variation_id = _sc_vid
                    entities.attributes = _sc_attrs
                    logger.info(
                        f"Step 3.6: self-contained sample form — resolved "
                        f"variation_id={_order_variation_id} without prompting | "
                        f"attrs={entities.attributes}"
                    )

                if not _order_variation_id:
                    matched = _filter_variations_by_entities(all_variations, entities)
                    if len(matched) == 1:
                        _order_variation_id = matched[0]["id"]
                        logger.info(f"Step 3.6: Resolved variation_id={_order_variation_id} from attributes")
                    else:
                        logger.info(f"Step 3.6: Attributes matched {len(matched)} variations, asking user")
                    if len(matched) > 1 and len(matched) < len(all_variations):
                        variation_labels = [
                            " / ".join(_get_safe_options(v.get("attributes", [])).values())
                            for v in matched
                        ]
                        prompt_msg = (
                            f"I found **{len(matched)}** variants of **{_order_product_name}** matching your description:\n\n"
                            + "\n".join(f"• {lbl}" for lbl in variation_labels if lbl)
                            + "\n\nWhich one would you like?"
                        )
                    else:
                        prompt_msg = build_variant_prompt(_order_product_raw or {}, _order_product_name, getattr(entities, 'attributes', {}))
                    elapsed = time.time() - start_time
                    return jsonify({
                        "success": True,
                        "bot_message": prompt_msg,
                        "intent": intent.value,
                        "products": [format_product(_order_product_raw)] if _order_product_raw else [],
                        "suggestions": [],
                        "session_id": session_id,
                        "metadata": {
                            "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                            "pending_product_id": _order_product_id,
                            "pending_product_name": _order_product_name,
                            "pending_quantity": entities.quantity,
                            "resolved_attributes": getattr(entities, 'attributes', {}),
                            "response_time_ms": round(elapsed * 1000),
                        },
                        "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                        "pagination": default_pagination(page),
                    }), 200

    # Simple product or resolved variation — go to cart confirmation
    logger.info(f"Step 3.6: Product resolved, proceeding to cart confirmation | product_id={_order_product_id} | variation_id={_order_variation_id} | quantity={entities.quantity}")

    quantity = entities.quantity or 1
    variant_label = ""
    if _order_variation_id and _order_product_raw:
        attrs = (_order_product_raw or {}).get("attributes", [])
        if isinstance(attrs, list):
            variant_label = " / ".join(
                a.get("option", "") for a in attrs if isinstance(a, dict) and a.get("option")
            )

    variant_suffix = f" ({variant_label})" if variant_label else ""
    cart_msg = f"Got it — add **{_order_product_name}**{variant_suffix} ×{quantity} to your cart?"

    elapsed = time.time() - start_time
    return jsonify({
        "success": True,
        "bot_message": cart_msg,
        "intent": "guided_flow",
        "products": [],
        "suggestions": ["Yes, add it", "No thanks"],
        "session_id": session_id,
        "metadata": {
            "pending_product_id": _order_product_id,
            "pending_product_name": _order_product_name,
            "pending_quantity": quantity,
            "pending_variation_id": _order_variation_id,
            "resolved_attributes": getattr(entities, 'attributes', {}),
            "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
            "response_time_ms": round(elapsed * 1000),
        },
        "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
        "pagination": default_pagination(page),
    }), 200