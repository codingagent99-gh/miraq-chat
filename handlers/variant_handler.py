"""
handlers/variant_handler.py — Steps 3.55, 3.7, 5.5: Variant and variation handling.
"""

import time
import re
from types import SimpleNamespace
from flask import jsonify

from app_config import DEFAULT_PER_PAGE, CLASSIFIER_PROVIDER_TAG, get_currency_symbol, ORDER_CREATE_INTENTS
from models import Intent, WooAPICall
from woo_client import woo_client
from formatters import format_product, format_variation, _filter_variations_by_entities
from response_generator import generate_bot_message, generate_suggestions
from conversation_flow import FlowState
from chat_logger import get_logger, sanitize_log_string
from formatters import _entities_to_dict
from handlers.chat_utils import (
    default_pagination,
    build_pagination,
    build_variant_prompt,
    _compute_variant_options,
    _attribute_display_name,
    _resolve_attribute_term_name,
    _resolve_option_display_name,
    _get_safe_options,
    _variation_matches_resolved_neutral,
    score_variation_against_text,
    _STRIP_QUOTES_RE,
    _TOKENIZE_RE,
)
from api_builder import match_variation_to_entities, match_variations_all_attributes
from utils.attr_values import normalize_attr_value, attr_name_matches, attr_values_equal
from datetime import datetime, timezone
from sqlalchemy.orm.attributes import flag_modified
from store_registry import get_store_loader
from ecommerce import endpoints

logger = get_logger("miraq_chat")


def _slugify(s: str) -> str:
    """
    Normalise a display-name or WC attribute slug to a bare alphanumeric key
    for fallback comparison purposes.
    """
    return re.sub(r'[^a-z0-9]+', '', str(s).lower())


def _build_display_to_slug(store_loader) -> dict:
    """
    Build {taxonomy: {display_name_lower: slug}} from all_attributes_raw.

    Example output:
        {
            "pa_sample-size": {"chip card": "chip-card", "4x4": "4x4"},
            "pa_finish":       {"matte": "matte", "gloss": "gloss"},
        }

    This is the authoritative display-name → WC slug map loaded once at startup
    from the custom all-attributes endpoint, making variation matching a direct
    lookup rather than a heuristic comparison.
    """
    result: dict = {}
    if not store_loader:
        return result
    for attr in getattr(store_loader, "attribute_by_key", {}).values():
        taxonomy = getattr(attr, "backend_ref", {}).get("taxonomy") or getattr(attr, "key", "")
        if taxonomy:
            result[taxonomy] = {
                term.name.lower(): (getattr(term, "backend_ref", {}).get("slug") or term.key)
                for term in getattr(attr, "terms", [])
                if getattr(term, "name", "")
            }
    return result


def _variation_matches_resolved(var: dict, prev_resolved: dict, display_to_slug: dict) -> bool:
    """
    Returns True when ALL resolved attributes match this variation.

    Resolved attributes are stored as display names (e.g. "Chip Card").
    WC REST API variation attributes carry option slugs (e.g. "chip-card").
    display_to_slug converts display names → slugs for a direct comparison,
    with a _slugify fallback for any taxonomy not in the lookup.
    """
    try:
        store_loader = get_store_loader()
    except Exception:
        store_loader = None
    return _variation_matches_resolved_neutral(var, prev_resolved, display_to_slug, store_loader)


def handle_variant_selection(
    current_flow_state,
    intent,
    entities,
    message,
    customer_id,
    session_id,
    page,
    start_time,
    user_context,
    _resolve_variant,
):
    """
    Step 3.55: Resolve variant selection from user response.
    Returns Flask response or None.
    """

    _ABANDON_INTENTS = {
        Intent.PRODUCT_LIST, Intent.CATEGORY_BROWSE,
        Intent.CATEGORY_LIST, Intent.PRODUCT_QUICK_SHIP,
        Intent.GREETING,
    }

    is_searching_new_product = False
    if intent in (Intent.PRODUCT_SEARCH, Intent.FILTER_BY_ATTRIBUTE):
        new_id = getattr(entities, 'product_id', None)
        pending_id = user_context.get("pending_product_id")
        if new_id and pending_id and new_id != pending_id:
            is_searching_new_product = True

    if current_flow_state == FlowState.AWAITING_VARIANT_SELECTION and (intent in _ABANDON_INTENTS or is_searching_new_product):
        logger.info(
            f"Step 3.55: Abandoning variant flow — new intent={intent.value} detected | "
            f"message=\"{sanitize_log_string(message)}\""
        )
        user_context.pop("pending_product_id", None)
        user_context.pop("pending_product_name", None)
        user_context.pop("pending_quantity", None)
        user_context.pop("resolved_attributes", None)
        return None

    if not (current_flow_state == FlowState.AWAITING_VARIANT_SELECTION and customer_id):
        return None

    _var_product_id = user_context.get("pending_product_id") or getattr(entities, 'product_id', None)
    _var_product_name = user_context.get("pending_product_name") or getattr(entities, 'product_name', None) or "the product"
    _var_quantity = user_context.get("pending_quantity")
    logger.info(f"Step 3.55: Variant selection response | pending_product_id={_var_product_id} | pending_quantity={_var_quantity}")

    if not _var_product_id:
        return None
    
    # ── Shopify: load variations from in-memory store loader ──────────────
    _sl_product = None
    _sl = None
    try:
        _sl = get_store_loader()
        if _sl:
            _is_shopify_id = isinstance(_var_product_id, str) and _var_product_id.startswith("gid://")
            _sl_product = None
            if _is_shopify_id:
                _sl_product = next(
                    (p for p in (_sl.products or [])
                    if p.get("id") == _var_product_id),
                    None,
                )
    except Exception:
        pass

    _is_shopify = isinstance(_var_product_id, str) and _var_product_id.startswith("gid://")

    if _is_shopify:
        if _sl_product:
            # Load variations from in-memory store loader (existing logic)
            all_variations = _sl_product.get("variations", [])
            parent_raw = _sl_product
            logger.info(f"Step 3.55: Loaded {len(all_variations)} Shopify variations from store loader.")
        else:
            # Path B: Cache miss — fetch live from Shopify GraphQL
            logger.warning(
                f"Step 3.55: Shopify product {_var_product_id} missed cache. "
                f"Attempting live Shopify fallback..."
            )
            _live_product = None
            try:
                from store_loader.shopify_fetcher import fetch_single_product
                if _sl and _sl.shopify_domain:
                    _live_product = fetch_single_product(
                        store_domain=_sl.shopify_domain,
                        admin_token=_sl._get_shopify_token(),
                        product_gid=_var_product_id,
                        token_manager=_sl._token_manager,
                        storefront_url=getattr(_sl, "storefront_url", ""),
                    )
            except Exception as _live_err:
                logger.error(
                    f"Step 3.55: Live Shopify fallback exception "
                    f"for {_var_product_id}: {_live_err}",
                    exc_info=True,
                )

            if _live_product:
                parent_raw = _live_product
                all_variations = _live_product.get("variations", [])
                logger.info(
                    f"Step 3.55: Live fallback successful — "
                    f"{len(all_variations)} variations for {_var_product_id}"
                )
            else:
                logger.error(
                    f"Step 3.55: Live fallback returned empty for {_var_product_id}. "
                    f"Product may not exist on Shopify. Aborting."
                )
                all_variations = []
                parent_raw = {}
                return None

    else:
        # WooCommerce: Safely execute REST API call knowing it's genuinely a Woo product
        all_variations = []
        page_num = 1
        while True:
            var_resp = woo_client.execute(endpoints.list_variants(
                product_id=_var_product_id,
                page=page_num,
                per_page=100,
                status="publish",
                description=f"Fetch variations for variant selection of '{_var_product_name}'",
            ))
            batch = var_resp.get("data", []) if var_resp.get("success") else []
            all_variations.extend(batch)
            if len(batch) < 100:
                break
            page_num += 1

        parent_resp = woo_client.execute(endpoints.fetch_product(
            product_id=_var_product_id,
            description=f"Fetch parent product '{_var_product_name}'",
        ))
        parent_raw = parent_resp.get("data", {}) if parent_resp.get("success") else {}
        
    all_variations = [v for v in all_variations if v.get("attributes")]

    # Load store_loader once for slug→display-name resolution and the slug lookup
    _sl = None
    try:
        _sl = get_store_loader()
    except Exception:
        pass

    # Build the authoritative display-name → slug map (used throughout this handler)
    display_to_slug = _build_display_to_slug(_sl)

    prev_resolved = user_context.get("resolved_attributes", {})

    # Extract ALL variation-capable attributes from the parent product
    candidate_options = {}
    for attr in parent_raw.get("attributes", []):
        if attr.get("variation"):
            name = attr.get("name", "")
            nice_name = _attribute_display_name(name, _sl)
            candidate_options[nice_name] = set(str(o) for o in attr.get("options", []) if str(o).strip())

    user_msg_lower = message.lower()
    user_msg_clean = _STRIP_QUOTES_RE.sub('', user_msg_lower)

    stripped_text = re.sub(r'[^\w\s]', ' ', user_msg_clean)
    msg_for_extraction = f" {stripped_text} "
    msg_for_extraction = re.sub(r'\s+', ' ', msg_for_extraction)

    # Catch newly spoken attributes from the user's message
    for nice_name, opts in candidate_options.items():
        for opt in opts:
            opt_clean = _STRIP_QUOTES_RE.sub('', opt.lower()).strip()
            opt_for_exact = re.sub(r'[^\w\s]', ' ', opt_clean)
            opt_for_exact = re.sub(r'\s+', ' ', opt_for_exact).strip()

            opt_normalised = re.sub(r'\s+', '', opt_for_exact)
            msg_normalised  = re.sub(r'\s+', '', stripped_text)
            if opt_normalised and re.search(
                r'(?<![a-z0-9])' + re.escape(opt_normalised) + r'(?![a-z0-9])',
                msg_normalised
            ):
                prev_resolved[nice_name] = opt

            if opt_for_exact and f" {opt_for_exact} " in msg_for_extraction:
                prev_resolved[nice_name] = opt
            elif opt_clean == user_msg_clean.strip():
                prev_resolved[nice_name] = opt

    if _resolve_variant:
        user_text_lower = message.lower()
        user_text_clean = _STRIP_QUOTES_RE.sub('', user_text_lower)
        user_tokens = set(_TOKENIZE_RE.findall(user_text_clean))

        text_for_exact = re.sub(r'[^\w\s]', ' ', user_text_clean)

        scores = []
        for var in all_variations:
            if not var.get("attributes"): continue
            base_score = score_variation_against_text(var, user_text_clean, user_tokens)

            opts = _get_safe_options(var.get("attributes", []), _sl)
            for opt_val in opts.values():
                clean_opt = _STRIP_QUOTES_RE.sub('', opt_val.lower()).strip()
                opt_for_exact = re.sub(r'[^\w\s]', ' ', clean_opt)
                if opt_for_exact and f" {opt_for_exact} " in f" {text_for_exact} ":
                    base_score += 100

            scores.append((var, base_score))

        max_score = max((s for _, s in scores), default=0)
        matched = [var for var, s in scores if s == max_score] if max_score > 0 else all_variations

        logger.debug(f"Step 3.55 Scoring: user_text_clean='{user_text_clean}'")
        logger.debug(f"Step 3.55 Scoring: max_score={max_score} | variations_tied_for_max={len(matched)}")
        if len(matched) < 5:
            logger.debug(f"Step 3.55 Scoring: Matched variants = {[v['id'] for v in matched]}")

        # ── Tiebreak: direct slug-based lookup against prev_resolved ──────────
        # The display_to_slug map converts "Chip Card" → "chip-card" so we can
        # compare directly against the WC API's option slugs.  No scoring
        # heuristics needed once we have the authoritative name→slug mapping.
        if len(matched) != 1 and prev_resolved:
            direct = [v for v in matched if _variation_matches_resolved(v, prev_resolved, display_to_slug)]
            if direct:
                matched = direct
                logger.info(
                    f"Step 3.55: Slug-based tiebreak | "
                    f"matched_count={len(matched)} | ids={[v['id'] for v in matched]}"
                )

        # ── Final pass: search all_variations (catches scoring edge-cases) ────
        if len(matched) > 1 and prev_resolved:
            all_direct = [v for v in all_variations if _variation_matches_resolved(v, prev_resolved, display_to_slug)]
            if all_direct:
                if len(all_direct) == 1:
                    logger.info(f"Step 3.55: Final slug-match resolved tie → variation_id={all_direct[0]['id']}")
                else:
                    logger.warning(f"Step 3.55: Final slug-match still ambiguous → candidates={[v['id'] for v in all_direct]}")
                matched = all_direct

    else:
        matched = _filter_variations_by_entities(all_variations, entities)
        if len(matched) != 1:
            user_text_lower = message.lower()
            candidates = matched if len(matched) > 1 else all_variations
            text_matched = [
                var for var in candidates
                if var.get("attributes") and all(
                    opt.lower() in user_text_lower
                    for opt in _get_safe_options(var.get("attributes", []), _sl).values()
                )
            ]
            if text_matched and len(text_matched) < len(candidates):
                matched = text_matched

    # Check if all REQUIRED wildcard/variation axes have been resolved
    missing_required = []
    resolved_keys_lower = {k.lower() for k in prev_resolved.keys()}
    for nice_name in candidate_options.keys():
        if nice_name.lower() not in resolved_keys_lower:
            missing_required.append(nice_name)

    is_fully_resolved = len(missing_required) == 0

    if len(matched) > 1 and is_fully_resolved:
        # Several fit (e.g. two "Any size" Porcelain / Ribbed rows, 8263 $23
        # and 8265 $567). Prefer the variant naming the most options, then the
        # store's own variant order — not whatever order the API listed.
        def _named_options(v):
            attrs = v.get("attributes") or []
            if isinstance(attrs, dict):
                return sum(1 for x in attrs.values() if x)
            return sum(1 for a in attrs if isinstance(a, dict) and a.get("option"))

        matched = sorted(
            matched,
            key=lambda v: (-_named_options(v), v.get("menu_order") or 0, v.get("id") or 0),
        )

    if len(matched) >= 1 and is_fully_resolved:
        _resolved_variation = matched[0]
        _resolved_variation_id = _resolved_variation["id"]
        logger.info(f"Step 3.55: Resolved to variation_id={_resolved_variation_id}")
        user_context["pending_variation_id"] = _resolved_variation_id

        if _resolved_variation.get("stock_status") == "outofstock" or _resolved_variation.get("in_stock") is False:
            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": f"I'm sorry, but that specific variant is currently out of stock! 😔\n\nWould you like to choose a different finish or size?",
                "intent": "guided_flow",
                "products": [],
                "suggestions": ["Show me other options", "Cancel"],
                "session_id": session_id,
                "metadata": {
                    "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                    "pending_product_id": _var_product_id,
                    "pending_product_name": _var_product_name,
                    "pending_quantity": _var_quantity,
                    "response_time_ms": round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                "pagination": default_pagination(page),
            }), 200

        _variant_label = " / ".join(prev_resolved.values())

        _variant_price = endpoints.parse_variant(_resolved_variation)["price"]

        user_context["resolved_attributes"] = prev_resolved

        if not _var_quantity:
            # _price_line = f"\n**Unit Price:** {get_currency_symbol()}{_variant_price}" if _variant_price else ""
            elapsed = time.time() - start_time

            _pending_action = user_context.get("pending_action", "order")

            if _pending_action == "cart":
                user_context.pop("pending_action", None)
                _pending_name = f"{_var_product_name} — {_variant_label}"
                user_context["pending_product_name"] = _pending_name
                return jsonify({
                    "success": True,
                    "bot_message": (
                        f"Here's **{_pending_name}**.\n\n"
                        # f"{_price_line}\n\n"
                        f"Would you like to add it to your cart?"
                    ),
                    "intent": "guided_flow",
                    "products": [],
                    "suggestions": ["Yes, add it", "No thanks"],
                    "session_id": session_id,
                    "metadata": {
                        "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
                        "pending_product_id": _var_product_id,
                        "pending_product_name": _pending_name,
                        "pending_variation_id": _resolved_variation_id,
                        "resolved_attributes": prev_resolved,
                        "response_time_ms": round(elapsed * 1000),
                    },
                    "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
                    "pagination": default_pagination(page),
                }), 200

            return jsonify({
                "success": True,
                "bot_message": (
                    f"Great choice! Here's what you selected:\n\n"
                    f"**Product:** {_var_product_name}\n"
                    f"**Variant:** {_variant_label}\n\n"
                    # f"{_price_line}\n\n"
                    f"How many would you like to order? Type any number of quantities you need in the chat. 🛒"
                ),
                "intent": "guided_flow",
                "products": [],
                "suggestions": ["Cancel"],
                "session_id": session_id,
                "metadata": {
                    "flow_state": FlowState.AWAITING_QUANTITY.value,
                    "pending_product_id": _var_product_id,
                    "pending_product_name": _var_product_name,
                    "pending_variation_id": _resolved_variation_id,
                    "resolved_attributes": prev_resolved,
                    "response_time_ms": round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_QUANTITY.value,
                "pagination": default_pagination(page),
            }), 200

        quantity = _var_quantity or 1
        variant_suffix = f" ({_variant_label})" if _variant_label else ""
        cart_msg = f"Got it — add **{_var_product_name}**{variant_suffix} ×{quantity} to your cart?"
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": cart_msg,
            "intent": "guided_flow",
            "products": [],
            "suggestions": ["Yes, add it", "No thanks"],
            "session_id": session_id,
            "metadata": {
                "pending_product_id": _var_product_id,
                "pending_product_name": _var_product_name,
                "pending_quantity": quantity,
                "pending_variation_id": _resolved_variation_id,
                "resolved_attributes": prev_resolved,
                "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
                "response_time_ms": round(elapsed * 1000),
            },
            "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
            "pagination": default_pagination(page),
        }), 200

    # ── Fallback: Need to ask for missing info ──
    resolved_attributes = dict(prev_resolved) if prev_resolved else {}

    if not is_fully_resolved:
        prompt_msg = build_variant_prompt(parent_raw, _var_product_name, resolved_attributes, all_variations, display_to_slug, resolved_attr_values=user_context.get("resolved_attr_values"))
        prompt_msg = prompt_msg.replace("Sorry, I couldn't find that exact variant. ", "")
    elif len(matched) > 1:
        attr_values_all = {}
        for v in matched:
            if v.get("stock_status") == "outofstock" or v.get("in_stock") is False:
                continue
            for name, opt in _get_safe_options(v.get("attributes", []), _sl).items():
                if name and opt:
                    attr_values_all.setdefault(name, set()).add(opt)

        _already_resolved = {k.lower() for k in resolved_attributes}

        for attr in parent_raw.get("attributes", []):
            if isinstance(attr, dict) and attr.get("variation") is True:
                name = attr.get("name", "")
                nice_name = _attribute_display_name(name, _sl)
                if nice_name and nice_name.lower() not in _already_resolved:
                    opts = attr.get("options", [])
                    if opts:
                        if nice_name not in attr_values_all:
                            attr_values_all[nice_name] = set()
                        for o in opts:
                            if str(o).strip():
                                attr_values_all[nice_name].add(str(o).strip())

        ambiguous = {
            k: sorted(list(v))
            for k, v in attr_values_all.items()
            if len(v) > 1 and k.lower() not in _already_resolved
        }

        if ambiguous:
            lines = [f"Great, I found **{_var_product_name}** in your selected options! I just need a bit more info:\n"]
            for attr_name, options in ambiguous.items():
                lines.append(f"• **{attr_name}:** {', '.join(options)}")
            lines.append("\nWhich combination would you like?")
            prompt_msg = "\n".join(lines)
        else:
            variation_labels = [
                " / ".join(_get_safe_options(v.get("attributes", []), _sl).values())
                for v in matched
            ]
            prompt_msg = (
                f"I found **{len(matched)}** variants of **{_var_product_name}** matching your description:\n\n"
                + "\n".join(f"• {lbl}" for lbl in variation_labels if lbl)
                + "\n\nWhich one would you like?"
            )
    else:
        prompt_msg = build_variant_prompt(parent_raw, _var_product_name, resolved_attributes, all_variations, display_to_slug, resolved_attr_values=user_context.get("resolved_attr_values"))
        if len(all_variations) > 0:
            prompt_msg = "Sorry, I couldn't find that exact variant. " + prompt_msg

    user_context["resolved_attributes"] = resolved_attributes

    _variant_options = _compute_variant_options(parent_raw, resolved_attributes, all_variations, display_to_slug)

    elapsed = time.time() - start_time
    return jsonify({
        "success": True,
        "bot_message": prompt_msg,
        "intent": "guided_flow",
        "products": [],
        "suggestions": ["Cancel"],
        "variant_options": _variant_options,
        "session_id": session_id,
        "metadata": {
            "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
            "pending_product_id": _var_product_id,
            "pending_product_name": _var_product_name,
            "pending_quantity": _var_quantity,
            "resolved_attributes": resolved_attributes,
            "response_time_ms": round(elapsed * 1000),
        },
        "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
        "pagination": default_pagination(page),
    }), 200


_PROMOTABLE_INTENTS = {Intent.FILTER_BY_ATTRIBUTE, Intent.PRODUCT_SEARCH, Intent.PRODUCT_VARIATIONS}


def promote_fully_specified_single_product(intent, entities, all_products_raw) -> bool:
    """Treat an attribute search as "this product, this variant" when it is one.

    "show me Bravique Ash Stone Block Mosaic / Matte / 12x24" never names the
    product "Bravique Mosaic" as a phrase (the colour sits between its words),
    so it runs as an attribute filter. The filter finds exactly that one
    product, but with no product_id the variant step is skipped: the shopper
    gets the parent card, whose Order button then sends only
    "order 3 Bravique Mosaic" and every option is asked again.

    Promoted only when it is unambiguous — exactly one product came back AND
    the attributes in the message pin exactly one of its variations with EVERY
    option named. "show me matte tiles" that happens to find one product is
    left alone (colour and size not named), so browsing still shows the card.

    The attribute half of an OR pair counts: the colour above was paired with
    the category "stone" (cat OR colour), and only the colour is a variation
    option. On promotion it is folded into entities.attributes so the variant
    step matches on it too. Returns True when entities were promoted.
    """
    if intent not in _PROMOTABLE_INTENTS or getattr(entities, "product_id", None):
        return False
    parents = [p for p in (all_products_raw or []) if isinstance(p, dict) and not p.get("parent_id")]
    if len(parents) != 1:
        return False
    parent = parents[0]
    variations = parent.get("variations") or []
    # Woo REST lists variation ids only; the store's products-advanced call
    # embeds the variation dicts this needs. Without them there is nothing to check.
    if not variations or not isinstance(variations[0], dict):
        return False

    def _pair_get(pair, name):
        return pair.get(name) if isinstance(pair, dict) else getattr(pair, name, None)

    attrs = dict(getattr(entities, "attributes", None) or {})
    for pair in getattr(entities, "attr_tag_or_pairs", None) or []:
        key = _pair_get(pair, "attr_key") or (_pair_get(pair, "attr_taxonomy") or "").removeprefix("pa_")
        term = _pair_get(pair, "attr_term")
        if key and term and key not in attrs:
            attrs[key] = term
    if not attrs:
        return False

    from api_builder import _normalize_variation_attrs
    from utils.attr_values import attr_name_matches

    matches, unsatisfied = match_variations_all_attributes(variations, SimpleNamespace(attributes=attrs))
    if len(matches) != 1 or unsatisfied:
        return False

    named = [k.replace("-", " ").strip().lower() for k in attrs]
    for axis, value in _normalize_variation_attrs(matches[0]).items():
        if value and not any(attr_name_matches(n, axis) for n in named):
            return False          # an option the shopper didn't name — not a full spec

    logger.info(
        f"Step 3.6b: attribute search pins one variation of the only result — "
        f"treating as product '{parent.get('name')}' (id={parent.get('id')}), "
        f"variation_id={matches[0].get('id')}"
    )
    entities.product_id = parent.get("id")
    entities.product_name = parent.get("name")
    entities.attributes = attrs
    return True


def _seed_resolved_from_entities(entities, variations: list, store_loader, parent_attributes=None) -> dict:
    """
    Map the attributes the user already stated (entities.attributes) onto the
    variation axis they belong to, by matching VALUES against each axis's
    options. Returns {axis_display_name: matched_option_display}.

    Matching on value (not key) sidesteps classifier key fragmentation —
    e.g. entities may carry {'colors 2': 'beige'} or {'colors': 'adams-beige'},
    but we just look for which axis has an option that corresponds to 'beige'.
    """
    seeded: dict = {}
    ent_attrs = getattr(entities, "attributes", None) or {}
    if not ent_attrs or not variations:
        return seeded

    # Collect the requested values, normalised (strip non-alphanumerics, lower).
    def _norm(s):
        return re.sub(r'[^a-z0-9]+', '', str(s).lower())

    requested = set()
    for v in ent_attrs.values():
        for part in re.split(r'\s*(?:,|and|&)\s*', str(v), flags=re.IGNORECASE):
            n = _norm(part)
            if n:
                requested.add(n)
    if not requested:
        return seeded

    # For each axis present on the variations, see if any of its option values
    # corresponds to a requested value (substring either direction handles
    # "beige" vs "adams beige").
    for var in variations:
        opts = _get_safe_options(var.get("attributes", []), store_loader)
        for axis_name, opt_display in opts.items():
            if axis_name in seeded:
                continue
            opt_norm = _norm(opt_display)
            if not opt_norm:
                continue
            for req in requested:
                if req and (req in opt_norm or opt_norm in req):
                    seeded[axis_name] = opt_display
                    break

    # An axis every variant leaves on "Any" never shows its values on the
    # variants (Tavriq's sample sizes 3"x3" / 6"x6" exist only as product
    # options). Seed it from the product's own options — exact value only.
    for pattr in parent_attributes or []:
        if not (isinstance(pattr, dict) and pattr.get("variation")):
            continue
        axis_name = _attribute_display_name(pattr.get("name", ""), store_loader)
        if not axis_name or axis_name in seeded:
            continue
        for opt in pattr.get("options") or []:
            if _norm(opt) and _norm(opt) in requested:
                seeded[axis_name] = str(opt)
                break
    return seeded


def _variations_matching_resolved(variations: list, resolved: dict, store_loader) -> list:
    """
    Variations whose options match EVERY axis in `resolved`, in-stock ones first.

    Wildcard variations — axis present but blank — are deliberately skipped: a
    blank axis means "any", not "this value".

    Returns [] when nothing matches, so callers keep whatever default they had.
    """
    if not resolved or not variations:
        return []

    # resolved values and _get_safe_options values are both display names produced
    # by the same helper, so comparing them slugified is apples-to-apples.
    resolved_norm = {
        _slugify(axis): _slugify(val)
        for axis, val in resolved.items()
        if axis and val
    }
    if not resolved_norm:
        return []

    # A blank/absent axis is WooCommerce's "Any": the variant takes whatever
    # value the shopper picks (Tavriq Porcelain / Ribbed has "Any" sample
    # size). It matches, but ranks below a variant naming the value exactly.
    scored = []
    for pos, var in enumerate(variations):
        if not isinstance(var, dict):
            continue
        opts = _get_safe_options(var.get("attributes", []), store_loader)
        opts_norm = {_slugify(k): _slugify(v) for k, v in opts.items() if v}
        exact = 0
        ok = True
        for axis, val in resolved_norm.items():
            have = opts_norm.get(axis)
            if have == val:
                exact += 1
            elif have:              # a different, named value
                ok = False
                break
        if ok:
            scored.append((var, exact, pos))
    if not scored:
        return []

    def _rank(item):
        var, exact, pos = item
        out = var.get("stock_status") == "outofstock" or var.get("in_stock") is False
        return (-exact, out, var.get("menu_order") or 0, pos)

    return [var for var, _, _ in sorted(scored, key=_rank)]


def _fully_resolved_variation(
    variations: list,
    seeded: dict,
    variant_options: dict,
    store_loader,
    product_name: str = "",
):
    """
    The one variation the user has ALREADY fully specified, or None.

    `variant_options` is the authority on whether anything is still open: a
    non-empty dict means at least one axis has unanswered choices, so the user
    must still be prompted. When it is empty and the seeded axes pin a real
    variation, there is nothing left to ask and prompting is a dead end — that
    was the "please specify your options" reply with `variant_options: {}`.
    """
    if variant_options or not seeded:
        return None

    matches = _variations_matching_resolved(variations, seeded, store_loader)
    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            f"{len(matches)} variations match the fully-specified combination "
            f"{seeded} for '{product_name}' — taking the first in-stock one"
        )
    return matches[0]


def _variation_images_for_resolved(variations: list, resolved: dict, store_loader) -> list:
    """
    Return the image(s) of the variation that explicitly matches every axis the
    user has already resolved (e.g. {'Colors': 'Adams Graphite'}), so the product
    card shows the colour they actually named instead of the generic parent shot.

    Returns [] when nothing matches or the match has no image of its own, so the
    caller simply keeps the existing parent images.
    """
    from formatters import variation_image_urls

    for var in _variations_matching_resolved(variations, resolved, store_loader):
        imgs = variation_image_urls(var)
        if imgs:
            logger.info(
                f"Variant image override: using variation {var.get('id')} image(s) "
                f"for resolved={resolved}"
            )
            return imgs

    return []


# WooCommerce's own wording, so the chat says what the product page says.
_UNAVAILABLE_TEXT = (
    "Sorry, this product is unavailable. Please choose a different combination "
    "or a different product."
)
_NO_MATCH_TEXT = (
    "Sorry, no products matched your selection. Please choose a different "
    "combination or a different product."
)


def _variation_buyable(variation) -> bool:
    """Has a price and isn't out of stock (backorders count as buyable)."""
    if not variation or str(variation.get("price") or "").strip() == "":
        return False
    status = str(variation.get("stock_status") or "").lower()
    if status:
        return status != "outofstock"
    return variation.get("in_stock") is not False


def _wildcard_covering_variation(variations_raw, entities):
    """A variant left on "Any" for some option that still fits the request.

    WooCommerce matches the shopper's selection to such a variant (Quavelle's
    blank variant 8611 is "Any" for everything), so the product page says
    "unavailable" — not "no products matched" — when that variant can't be
    bought. Returns the first such variant, or None.
    """
    from api_builder import _normalize_variation_attrs
    dims = []
    for label, val in (getattr(entities, "attributes", None) or {}).items():
        vals = [normalize_attr_value(x) for x in str(val).split(",") if x.strip()]
        if vals:
            dims.append((label.replace("-", " ").strip().lower(), vals))
    if not dims:
        return None
    for v in variations_raw or []:
        attrs = _normalize_variation_attrs(v)
        wildcard, covered = False, True
        for ent_k, vals in dims:
            hit = False
            for k, vv in attrs.items():
                if not attr_name_matches(ent_k, k):
                    continue
                if not vv:
                    hit = wildcard = True
                elif any(vv == x or attr_values_equal(ent_k, x, vv) for x in vals):
                    hit = True
                break
            if not hit:
                covered = False
                break
        if covered and wildcard:
            return v
    return None


def _variation_unavailable_response(parent_formatted, conversation, page, start_time):
    """The requested variant exists but can't be bought (out of stock / no price)."""
    elapsed = round((time.time() - start_time) * 1000)
    return jsonify({
        "success": True,
        "bot_message": _UNAVAILABLE_TEXT,
        "intent": "product_variations",
        "products": [parent_formatted],
        "actions": [],
        "suggestions": [],
        "session_id": str(conversation.id),
        "metadata": {"variant_unavailable": True, "response_time_ms": elapsed},
        "flow_state": conversation.flow_state,
        "pagination": default_pagination(page),
    }), 200


def _no_variation_combination_response(
    parent_raw, parent_formatted, entities, unsatisfied,
    variations_raw, conversation, page, start_time,
):
    """
    Reply for "this product exists, but not in that combination".

    Names BOTH halves: which parts of the request the product does offer, and
    which it does not. Returning the closest-scoring variations instead — the
    old behaviour — showed six Ribbed tiles to someone who asked for White
    Ribbed, with a header claiming both. Silently dropping half a request is
    worse than saying it cannot be met.
    """
    _sl = None
    try:
        _sl = get_store_loader()
    except Exception:
        pass

    def _label(key):
        try:
            return str(_attribute_display_name(key, _sl) or "").strip()
        except Exception:
            return str(key).replace("-", " ").title().strip()

    def _natural_key(opt):
        # 8"x48" before 10"x63": compare the numbers as numbers, not text.
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(opt))]

    def _values(key, val):
        # The store's own names, once each. The request carries slugs, and a
        # size merges every spelling the catalog has ("12-x-24,12x24,12x24-3"),
        # which was printed as "12 x 24, 12x24, 12x24 3" instead of 12"x24".
        shown, seen = [], set()
        for raw in str(val).split(","):
            raw = raw.strip()
            if not raw:
                continue
            name = None
            try:
                term = _sl.resolve_attribute_term(key, raw) if _sl else None
                name = getattr(term, "name", None)
            except Exception:
                name = None
            name = str(name or raw.replace("-", " ")).strip()
            dedup = re.sub(r"[^a-z0-9]", "", name.lower())
            if dedup and dedup not in seen:
                seen.add(dedup)
                shown.append(name)
        return ", ".join(shown)

    missing_bits, have_bits = [], []
    for key, val in (entities.attributes or {}).items():
        bit = f"**{_label(key)}:** {_values(key, val)}"
        (missing_bits if key in unsatisfied else have_bits).append(bit)

    product_name = parent_raw.get("name") or "This product"

    # Still show what DID match. The request is only partly unmeetable, so
    # returning nothing throws away results the shopper can use — the point
    # is to be honest that one dimension was dropped, not to withhold the
    # rest. Matched against the SATISFIED dimensions only.
    _satisfied_attrs = {
        k: v for k, v in (entities.attributes or {}).items()
        if k not in unsatisfied
    }
    _partial = []
    if not unsatisfied:
        # Each option exists, just not together: show the closest variants
        # (the ones sharing the most of the request) instead of claiming
        # every option is "Available".
        _partial = match_variation_to_entities(variations_raw, entities)
        have_bits = []
    elif _satisfied_attrs:
        _shim = SimpleNamespace(attributes=_satisfied_attrs)
        _partial, _ = match_variations_all_attributes(variations_raw, _shim)

    # Same wording as the product page: an "Any" variant that fits but can't
    # be bought makes it "unavailable"; otherwise no variant has the combination.
    _wild = _wildcard_covering_variation(variations_raw, entities)
    lines = [_UNAVAILABLE_TEXT if _wild is not None and not _variation_buyable(_wild) else _NO_MATCH_TEXT]
    if have_bits:
        lines.append("")
        lines.append(f"Available: {' · '.join(have_bits)}")
    if missing_bits:
        lines.append(f"Not available: {' · '.join(missing_bits)}")

    if _partial and not unsatisfied:
        lines.append("")
        lines.append(f"Closest available option{'' if len(_partial) == 1 else 's'}:")
    elif _partial:
        _have_desc = " · ".join(have_bits) or "your other filters"
        lines.append("")
        lines.append(
            f"Here {'is' if len(_partial) == 1 else 'are'} the "
            f"**{len(_partial)}** matching {_have_desc}:"
        )
    for _v in _partial[:12]:
        _lbl = " / ".join(
            o for o in _get_safe_options(_v.get("attributes", []), _sl).values() if o
        )
        if _lbl:
            lines.append(f"• **{_lbl}**")

    # What the product DOES offer on the failed dimensions, so the shopper has
    # somewhere to go rather than just a dead end.
    _options: dict = {}
    for var in variations_raw or []:
        for name, opt in _get_safe_options(var.get("attributes", []), _sl).items():
            if not opt:
                continue
            for key in unsatisfied:
                if _label(key).strip().lower() == name.strip().lower():
                    _options.setdefault(name, set()).add(opt)

    _suggestions = []
    for name, opts in _options.items():
        shown = sorted(opts, key=_natural_key)[:6]
        lines.append("")
        lines.append(f"Available **{name.strip()}**: {', '.join(shown)}")
        _suggestions.extend(shown[:4])

    _products = [parent_formatted]
    for _v in _partial[:12]:
        _fv = format_variation(_v, parent_raw)
        if _v.get("url"):
            _fv["permalink"] = _v["url"]
        _products.append(_fv)

    elapsed = round((time.time() - start_time) * 1000)
    return jsonify({
        "success": True,
        "bot_message": "\r\n".join(lines),
        "intent": "product_variations",
        "products": _products,
        "actions": [],
        "suggestions": _suggestions[:6],
        "session_id": str(conversation.id),
        "metadata": {
            "unsatisfied_attributes": unsatisfied,
            "partial_matches": len(_partial),
            "variations_matched": len(_partial),
            "response_time_ms": elapsed,
        },
        "flow_state": conversation.flow_state,
        "pagination": default_pagination(page),
    }), 200


def handle_variation_product(
    intent,
    entities,
    api_responses,
    api_calls_to_execute,
    confidence,
    order_data,
    session_id,
    page,
    start_time,
    user_context=None,
    conversation=None,
    resolved_attr_values=None,
    customer_id=None,
    role="",
):
    VARIATION_INTENTS = {
        Intent.PRODUCT_SEARCH,
        Intent.PRODUCT_DETAIL,
        Intent.PRODUCT_VARIATIONS,
        Intent.PRODUCT_ATTRIBUTE_INFO,
    }
    if not (intent in VARIATION_INTENTS and entities.product_id):
        return None

    _sl = None
    try:
        _sl = get_store_loader()
    except Exception:
        pass

    display_to_slug = _build_display_to_slug(_sl)

    parent_product_raw = None
    variations_raw = []

    for resp in api_responses:
        if not resp.get("success"):
            continue
        data = resp.get("data")

        if isinstance(data, dict) and "products" in data:
            items = data["products"]
        elif isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = [data]
        else:
            items = []

        for item in items:
            if isinstance(item, dict) and item.get("id") == entities.product_id:
                parent_product_raw = item
                break

        if not parent_product_raw and items and isinstance(items[0], dict) and items[0].get("parent_id") is not None:
            variations_raw = items

        if parent_product_raw and parent_product_raw.get("variations"):
            variations_raw = parent_product_raw.get("variations")
            logger.debug(f"Step 3.7: variations_raw sample={variations_raw[:2]}")

    if not parent_product_raw:
        return None

    from formatters import format_product as _format_product
    parent_formatted = _format_product(parent_product_raw)

    category_mismatch_msg = ""
    if entities.category_name:
        product_cats = [c.lower() for c in parent_formatted.get("categories", [])]
        requested_cat = entities.category_name.lower()
        if product_cats and requested_cat not in product_cats:
            actual_cats = ", ".join(parent_formatted.get("categories", []))
            category_mismatch_msg = (
                f"**{parent_formatted['name']}** is not available in the "
                f"**{entities.category_name}** category — it's part of "
                f"**{actual_cats}**."
            )
            entities.category_name = actual_cats

    has_attributes = bool(entities.attributes)

    resolved_variation = None
    matched_variation = None
    variation_products = []

    if intent == Intent.PRODUCT_ATTRIBUTE_INFO:
        products = [parent_formatted]
        logger.info("Step 3.7: Attribute Info requested. Returning ONLY parent product card.")

    elif variations_raw and has_attributes:
        if intent == Intent.PRODUCT_DETAIL:
            matched_variations = match_variation_to_entities(variations_raw, entities)
            matched_variation = matched_variations[0] if len(matched_variations) == 1 else None
            if len(matched_variations) == 1:
                logger.info(
                    f"Step 3.7: Matched variation id={matched_variation.get('id')} | "
                    f"attrs={list(_get_safe_options(matched_variation.get('attributes', []), _sl).values())}"
                )
                resolved_variation = matched_variation
                _fv = format_variation(matched_variation, parent_product_raw)
                if matched_variation.get("url"):
                    _fv["permalink"] = matched_variation["url"]
                variation_products = [_fv]
            else:
                if len(matched_variations) > 1:
                    logger.info(f"Step 3.7: {len(matched_variations)} tied matches — falling back to filtered list")
                else:
                    logger.info("Step 3.7: match_variation_to_entities found no match — falling back to filtered list")
                filtered_vars = _filter_variations_by_entities(variations_raw, entities) if not matched_variations else matched_variations
                variation_products = []
                for v in filtered_vars:
                    fv = format_variation(v, parent_product_raw)
                    if v.get("url"):
                        fv["permalink"] = v["url"]
                    variation_products.append(fv)

        else:
            # Strict AND first. The best-score matcher below keeps whatever
            # scores highest, so "harmony white ribbed" came back with six
            # RIBBED variations and no White anywhere — the unmatched half of
            # the request silently dropped, while the header still claimed
            # "Ribbed / White". Better to say the combination does not exist.
            _strict, _unsatisfied = match_variations_all_attributes(
                variations_raw, entities
            )
            # Every option exists on some variant but never all together
            # (Kavrion Ivory Vein comes only in Matte, the shopper asked for
            # Polished). The best-score fallback used to list the 7 variants
            # sharing two of the three as "matching". It is the same answer
            # as a missing option: that combination is unavailable.
            if _unsatisfied or not _strict:
                logger.info(
                    f"Step 3.7: no variation satisfies "
                    f"{_unsatisfied or 'the combination'} for "
                    f"product {parent_product_raw.get('id')} — reporting the gap"
                )
                return _no_variation_combination_response(
                    parent_product_raw, parent_formatted, entities, _unsatisfied,
                    variations_raw, conversation, page, start_time,
                )

            matched_variations = _strict or match_variation_to_entities(variations_raw, entities)
            matched_variation = matched_variations[0] if len(matched_variations) == 1 else None
            if len(matched_variations) == 1:
                logger.info(
                    f"Step 3.7: Exact match found id={matched_variation.get('id')} "
                    f"for intent={intent.value}"
                )
                resolved_variation = matched_variation
                _fv = format_variation(matched_variation, parent_product_raw)
                if matched_variation.get("url"):
                    _fv["permalink"] = matched_variation["url"]
                variation_products = [_fv]
            elif len(matched_variations) > 1:
                logger.info(
                    f"Step 3.7: {len(matched_variations)} tied matches for intent={intent.value} "
                    f"— presenting all, user must choose"
                )
                variation_products = [parent_formatted]
                for v in matched_variations:
                    fv = format_variation(v, parent_product_raw)
                    if v.get("url"):
                        fv["permalink"] = v["url"]
                    variation_products.append(fv)
            else:
                filtered_vars = _filter_variations_by_entities(variations_raw, entities)
                if not filtered_vars and variations_raw:
                    start = (page - 1) * DEFAULT_PER_PAGE
                    filtered_vars = variations_raw[start: start + DEFAULT_PER_PAGE]
                if len(filtered_vars) == 1 and filtered_vars[0].get("attributes"):
                    resolved_variation = filtered_vars[0]
                    logger.info(
                        f"Step 3.7: Filter narrowed to single variation "
                        f"id={resolved_variation.get('id')}"
                    )
                variation_products = []
                for v in filtered_vars:
                    fv = format_variation(v, parent_product_raw)
                    if v.get("url"):
                        fv["permalink"] = v["url"]
                    variation_products.append(fv)

        products = variation_products

    elif variations_raw:
        total_variations = len(variations_raw)
        start = (page - 1) * DEFAULT_PER_PAGE
        end = start + DEFAULT_PER_PAGE
        page_slice = variations_raw[start:end]
        variation_products = []
        for v in page_slice:
            formatted = format_variation(v, parent_product_raw)
            if v.get("url"):                     
                formatted["permalink"] = v["url"]
            variation_products.append(formatted)
        products = variation_products
        logger.info(
            f"Step 3.7: No attribute filter — returning {len(variation_products)} of "
            f"{total_variations} variations (page {page})"
        )
    else:
        products = [parent_formatted]

    should_show_summary = (
        intent == Intent.PRODUCT_ATTRIBUTE_INFO
        or (intent == Intent.PRODUCT_VARIATIONS and not has_attributes)
    )

    if should_show_summary and (variations_raw or parent_product_raw):
        has_full_options = False
        for pa in parent_product_raw.get("attributes", []):
            if isinstance(pa, dict) and pa.get("options"):
                has_full_options = True
                break

        if not has_full_options:
            logger.info(f"Step 3.7: Parent attributes missing options. Fetching full product {entities.product_id}.")
            parent_resp = woo_client.execute(endpoints.fetch_product(
                product_id=entities.product_id,
                description=f"Fetch full parent product attributes for '{parent_formatted['name']}'",
            ))
            if parent_resp.get("success"):
                full_parent_data = parent_resp.get("data", {})
                parent_product_raw["attributes"] = full_parent_data.get("attributes", [])

        attr_values = {}
        for pa in parent_product_raw.get("attributes", []):
            if isinstance(pa, dict) and pa.get("name"):
                pa_name = _attribute_display_name(pa.get("name"), _sl)
                if pa_name not in attr_values:
                    attr_values[pa_name] = set()
                for opt in pa.get("options", []):
                    if str(opt).strip():
                        attr_values[pa_name].add(str(opt).strip())

        for var in variations_raw:
            opts = _get_safe_options(var.get("attributes", []), _sl)
            for k, v in opts.items():
                if k and str(v).strip():
                    if k not in attr_values:
                        attr_values[k] = set()
                    attr_values[k].add(str(v).strip())

        if attr_values:
            target_attrs = getattr(entities, 'target_attributes', [])

            if target_attrs and intent == Intent.PRODUCT_ATTRIBUTE_INFO:
                target_attrs_lower = [t.lower() for t in target_attrs]
                filtered_attr_values = {
                    k: v for k, v in attr_values.items()
                    if any(t in k.lower() or k.lower() in t for t in target_attrs_lower)
                }
                if filtered_attr_values:
                    attr_values = filtered_attr_values
                    intro_text = f"Here are the requested options for **{parent_formatted['name']}**:\n\n"
                else:
                    intro_text = f"I couldn't find those specific options, but here are all available options for **{parent_formatted['name']}**:\n\n"
            else:
                intro_text = f"Here are all the available options for **{parent_formatted['name']}**:\n\n"

            attr_summary = [
                f"• **{k}**: {', '.join(sorted(v_set))}"
                for k, v_set in attr_values.items() if v_set
            ]
            summary_text = intro_text + "\n".join(attr_summary)

            if intent == Intent.PRODUCT_ATTRIBUTE_INFO:
                bot_message = summary_text
            else:
                bot_message = f"{summary_text}\n\n{generate_bot_message(intent, entities, products, confidence, order_data)}"
        else:
            bot_message = generate_bot_message(intent, entities, products, confidence, order_data, customer_id=customer_id)

    else:
        bot_message = generate_bot_message(intent, entities, products, confidence, order_data, customer_id=customer_id)

    if category_mismatch_msg:
        bot_message = f"⚠️ {category_mismatch_msg}\n\n{bot_message}"

    if intent == Intent.PRODUCT_VARIATIONS and not variations_raw:
        if parent_product_raw.get("type", "simple") != "variable":
            bot_message = (
                f"**{parent_formatted['name']}** is a single standard product "
                f"and doesn't come in multiple variations. Here's the item:"
            )

    next_flow_state = FlowState.IDLE.value
    suggestions = generate_suggestions(intent, entities, products)

    if matched_variation is None and len(variation_products) > 1 and user_context is not None and conversation is not None:
        if intent in ORDER_CREATE_INTENTS:
            # Order intent tie — user must pick a specific variant before we can proceed.
            # Seed any axis the user ALREADY stated (e.g. "Adams Beige" → Colors: ADAMS Beige)
            # so the variant prompt only asks for the axes still missing, and the
            # stated color survives across turns instead of being re-asked.
            _seeded = _seed_resolved_from_entities(entities, variation_products, _sl)
            user_context["pending_product_id"] = parent_product_raw.get("id")
            user_context["pending_product_name"] = parent_formatted["name"]
            user_context["resolved_attributes"] = _seeded
            conversation.context_data = user_context
            flag_modified(conversation, "context_data")
            if _seeded:
                logger.info(f"Step 3.7: Seeded resolved axes from user input → {_seeded}")
            next_flow_state = FlowState.AWAITING_VARIANT_SELECTION.value
            suggestions = ["Cancel"]
        # Browsing intent — show all variations, remain IDLE

    # The exact variant asked for exists but can't be bought: say so, as the
    # product page does, instead of offering to add it to the cart.
    if (
        resolved_variation is not None
        and conversation is not None
        and intent in (Intent.PRODUCT_VARIATIONS, Intent.PRODUCT_DETAIL, Intent.PRODUCT_SEARCH)
        and not _variation_buyable(resolved_variation)
    ):
        logger.info(
            f"Step 3.7: variation {resolved_variation.get('id')} matched but is not "
            f"buyable (stock/price) — reporting unavailable"
        )
        return _variation_unavailable_response(parent_formatted, conversation, page, start_time)

    if resolved_variation and user_context is not None and conversation is not None:

        has_variation_flags = any(
            isinstance(attr, dict) and "variation" in attr
            for attr in parent_product_raw.get("attributes", [])
        )
        if not has_variation_flags:
            logger.info(
                f"Step 3.7: parent attributes missing variation flags — "
                f"fetching full product {parent_product_raw.get('id')} for wildcard validation."
            )
            _full_parent_resp = woo_client.execute(endpoints.fetch_product(
                product_id=parent_product_raw.get('id'),
                description="Fetch full parent product attributes for wildcard check",
            ))
            if _full_parent_resp.get("success"):
                parent_product_raw["attributes"] = (
                    _full_parent_resp.get("data", {}).get("attributes", [])
                )

        var_attrs = _get_safe_options(resolved_variation.get("attributes", []), _sl)

        # An "Any" option on the matched variant takes the value the shopper
        # asked for — if the product offers it (Tavriq Charcoal Mist / Matte
        # has "Any" sample size; 3"x3" is one of the product's sizes). The
        # value goes into resolved_attributes so the cart add carries it.
        _not_offered = None
        for _pattr in parent_product_raw.get("attributes", []):
            if not (isinstance(_pattr, dict) and _pattr.get("variation")):
                continue
            _axis = _attribute_display_name(_pattr.get("name", ""), _sl)
            if _axis in var_attrs:
                continue
            for _ek, _ev in (getattr(entities, "attributes", None) or {}).items():
                if not attr_name_matches(_ek, _pattr.get("name", "")):
                    continue
                _wanted = [w for w in str(_ev).split(",") if w.strip()]
                _opt = next(
                    (o for o in (_pattr.get("options") or [])
                     if any(attr_values_equal(_ek, w, o) for w in _wanted)),
                    None,
                )
                if _opt:
                    var_attrs[_axis] = _opt
                else:
                    _not_offered = _ek
                break
        # Show the chosen "Any" value on the card too, so its Order button
        # sends the full spec ("… / Tavriq Porcelain / 3"x3"") and the order
        # flow doesn't have to ask for the size again.
        _filled = [
            (k, v) for k, v in var_attrs.items()
            if k not in _get_safe_options(resolved_variation.get("attributes", []), _sl)
        ]
        if _filled and not _not_offered:
            for _card in variation_products or []:
                if _card.get("id") != resolved_variation.get("id"):
                    continue
                _card["attributes"] = list(_card.get("attributes") or []) + [
                    {"name": k, "option": v} for k, v in _filled
                ]
                _lbl = _card.get("variation_label") or ""
                _extra = " / ".join(v for _, v in _filled)
                _card["variation_label"] = f"{_lbl} / {_extra}" if _lbl else _extra
                _card["name"] = f"{parent_formatted.get('name', '')} - {_card['variation_label']}"

        if _not_offered:
            logger.info(
                f"Step 3.7: '{_not_offered}' value not offered by product "
                f"{parent_product_raw.get('id')} — reporting the gap"
            )
            return _no_variation_combination_response(
                parent_product_raw, parent_formatted, entities, [_not_offered],
                variations_raw, conversation, page, start_time,
            )

        all_variation_axes = {
            _attribute_display_name(attr.get("name", ""), _sl)
            for attr in parent_product_raw.get("attributes", [])
            if isinstance(attr, dict) and attr.get("variation")
        }
        missing_axes = all_variation_axes - set(var_attrs.keys())

        if missing_axes:
            if intent in ORDER_CREATE_INTENTS:
                # Order intent wildcard — need remaining axis before placing order
                logger.info(
                    f"Step 3.7: Variation {resolved_variation.get('id')} is wildcard — "
                    f"missing axes: {missing_axes} — → AWAITING_VARIANT_SELECTION"
                )
                user_context["pending_product_id"]   = parent_product_raw.get("id")
                user_context["pending_variation_id"] = resolved_variation.get("id")
                user_context["pending_product_name"] = parent_formatted["name"]
                user_context["resolved_attributes"]  = var_attrs
                conversation.context_data = user_context
                flag_modified(conversation, "context_data")

                logger.debug(f"Step 3.7: wildcard build_variant_prompt | resolved_attr_values={resolved_attr_values}")

                bot_message = build_variant_prompt(
                    parent_product_raw, parent_formatted["name"], var_attrs, variations_raw, display_to_slug,
                    resolved_attr_values=resolved_attr_values,
                )
                suggestions = ["Cancel"]
                next_flow_state = FlowState.AWAITING_VARIANT_SELECTION.value
            # Browsing intent — display matched variation, remain IDLE

        else:
            variation_name = (
                resolved_variation.get("variation_label")
                or " / ".join(var_attrs.values())
                or "this variant"
            )
            pending_name = f"{parent_formatted['name']} — {variation_name}"

            user_context["pending_product_id"]   = parent_product_raw.get("id")
            user_context["pending_variation_id"] = resolved_variation.get("id")
            user_context["pending_product_name"] = pending_name
            user_context["resolved_attributes"]  = var_attrs
            conversation.context_data = user_context
            flag_modified(conversation, "context_data")

            bot_message = (
                f"Here's **{pending_name}**.\n\n"
                f"Would you like to add it to your cart?"
            )
            suggestions = ["Yes, add it", "No thanks"]
            next_flow_state = FlowState.AWAITING_CART_CONFIRMATION.value
            logger.info(
                f"Step 3.7: Single variation fully resolved — "
                f"product_id={parent_product_raw.get('id')} "
                f"variation_id={resolved_variation.get('id')} "
                f"→ AWAITING_CART_CONFIRMATION"
            )

    # ── Pagination ──
    if variations_raw and not has_attributes and intent != Intent.PRODUCT_ATTRIBUTE_INFO:
        total_variations = len(variations_raw)
        total_pages = max(1, -(-total_variations // DEFAULT_PER_PAGE))
        pagination = {
            "page": page,
            "per_page": DEFAULT_PER_PAGE,
            "total_items": total_variations,
            "total_pages": total_pages,
            "has_more": page < total_pages,
        }
    else:
        pagination = build_pagination(page, api_responses, api_calls_to_execute)

    elapsed = time.time() - start_time
    metadata = {
        "confidence": round(confidence, 2),
        "products_count": len(products),
        "provider": CLASSIFIER_PROVIDER_TAG,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "response_time_ms": round(elapsed * 1000),
        "intent_raw": intent.value,
        "entities": _entities_to_dict(entities),
        "variations_found": len(variations_raw),
        "variations_matched": len(products) if variations_raw else 0,
        "category_mismatch": bool(category_mismatch_msg),
        **(
            {
                "matched_variation_id": matched_variation.get("id"),
                "matched_variation_price": endpoints.parse_variant(matched_variation)["price"],
            }
            if matched_variation else {}
        ),
    }
    
    return jsonify({
        "success":     True,
        "bot_message": bot_message,
        "intent":      intent.value,
        "products":    products,
        "suggestions": suggestions,
        "session_id":  session_id,
        "metadata":    metadata,
        "pagination":  pagination,
        "flow_state":  next_flow_state,
    }), 200

def handle_quantity_and_variant_check(
    intent,
    entities,
    all_products_raw,
    order_data,
    order_create_intents,
    session_id,
    page,
    start_time,
    customer_id=None,
    resolved_attr_values=None,
):
    """
    Step 5.5: Detect when quantity or variant selection is still needed
    for an order intent. Returns Flask response or None.
    """
    if intent not in order_create_intents:
        return None

    _sl = None
    try:
        _sl = get_store_loader()
    except Exception:
        pass

    display_to_slug = _build_display_to_slug(_sl)

    products_formatted = []
    for p in all_products_raw:
        if not p.get("parent_id"):
            from formatters import format_product, format_custom_product
            if "featured_image" in p:
                products_formatted.append(format_custom_product(p))
            else:
                products_formatted.append(format_product(p))
    products_formatted = [p for p in products_formatted if p.get("name")]

    if not products_formatted:
        return None

    product = products_formatted[0]

    _requested_name = getattr(entities, 'order_item_name', None) or getattr(entities, 'product_name', None)
    if _requested_name and products_formatted:
        _req_lower = _requested_name.lower()
        _name_match = next(
            (p for p in products_formatted
            if _req_lower in p.get('name', '').lower()
            or p.get('name', '').lower() in _req_lower),
            None
        )
        if _name_match:
            product = _name_match
        else:
            logger.warning(
                f"Step 5.5: Name mismatch — user requested '{_requested_name}' but "
                f"API returned {[p.get('name') for p in products_formatted]}. Aborting order flow."
            )
            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": (
                    f"I couldn't find **{_requested_name}** in our catalog. "
                    "Could you double-check the product name?"
                ),
                "intent": intent.value,
                "products": [],
                "suggestions": ["Browse catalog", "Show all products"],
                "session_id": session_id,
                "metadata": {
                    "flow_state": FlowState.IDLE.value,
                    "response_time_ms": round(elapsed * 1000),
                },
                "flow_state": FlowState.IDLE.value,
                "pagination": default_pagination(page),
            }), 200

    logger.info(
        f"🛑 DEBUG STEP 5.5 | Product: {product.get('name')} | "
        f"Type: {product.get('type')} | "
        f"Variations Count: {len(product.get('variations', []))}"
    )

    if product.get("stock_status") == "outofstock":
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": f"I'm so sorry, but **{product['name']}** is currently out of stock!",
            "intent": intent.value,
            "products": products_formatted[:1],
            "suggestions": ["Show similar products", "Browse categories"],
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.IDLE.value,
                "response_time_ms": round(elapsed * 1000),
            },
            "flow_state": FlowState.IDLE.value,
            "pagination": default_pagination(page),
        }), 200

    _raw_for_prompt = {}
    _variations_for_cache = []
    if product.get("type") == "variable" or product.get("variations"):
        _raw_for_prompt = next((p for p in all_products_raw if not p.get("parent_id")), {})

        has_full_options = False
        for pa in _raw_for_prompt.get("attributes", []):
            if isinstance(pa, dict) and pa.get("options"):
                has_full_options = True
                break

        if not has_full_options:
            _pid = product.get("id", "")
            _is_shopify = isinstance(_pid, str) and _pid.startswith("gid://")
            if _is_shopify:
                # Shopify: attributes and variations are already in memory — never call Woo API
                logger.info(
                    f"Step 5.5: Shopify product {_pid} — "
                    f"loading attributes/variations from store loader, skipping Woo API."
                )
                try:
                    _sl_5 = get_store_loader()
                    _sl_prod = next(
                        (p for p in (_sl_5.products or []) if p.get("id") == _pid),
                        None,
                    ) if _sl_5 else None
                    if _sl_prod:
                        _raw_for_prompt["attributes"] = _sl_prod.get("attributes", [])
                        _raw_for_prompt["variations"] = _sl_prod.get("variations", [])
                except Exception as _e:
                    logger.warning(f"Step 5.5: store loader lookup failed for {_pid}: {_e}")
            else:
                logger.info(
                    f"Step 5.5: Parent attributes missing options. "
                    f"Fetching full product {_pid} from Woo API."
                )
                parent_resp = woo_client.execute(endpoints.fetch_product(
                    product_id=_pid,
                    description=f"Fetch full parent product attributes for '{product['name']}'",
                ))
                if parent_resp.get("success"):
                    _raw_for_prompt["attributes"] = parent_resp.get("data", {}).get("attributes", [])

        _variations_for_cache = _raw_for_prompt.get("variations", [])

    if not entities.quantity:
        if product.get("type") == "variable" or product.get("variations"):
            # _raw_for_prompt and _variations_for_cache are already populated above;
            # do NOT re-assign from all_products_raw here — that would clobber
            # the Shopify store-loader data loaded in the block above.

            if len(_variations_for_cache) == 1:
                _resolved_var = _variations_for_cache[0]
                if _resolved_var.get("stock_status") == "outofstock" or _resolved_var.get("in_stock") is False:
                    elapsed = time.time() - start_time
                    return jsonify({
                        "success": True,
                        "bot_message": f"I'm sorry, but that specific variant is currently out of stock! 😔",
                        "intent": intent.value,
                        "products": products_formatted[:1],
                        "suggestions": ["Show similar products", "Browse categories"],
                        "session_id": session_id,
                        "metadata": {
                            "flow_state": FlowState.IDLE.value,
                            "response_time_ms": round(elapsed * 1000),
                        },
                        "flow_state": FlowState.IDLE.value,
                        "pagination": default_pagination(page),
                    }), 200

                _var_price = endpoints.parse_variant(_resolved_var)["price"]
                _price_line = f"\n**Unit Price:** {get_currency_symbol()}{_var_price}" if _var_price else ""
                _var_label = " / ".join(_get_safe_options(_resolved_var.get("attributes", []), _sl).values())

                elapsed = time.time() - start_time
                return jsonify({
                    "success": True,
                    "bot_message": (
                        f"Great choice! Here's what you selected:\n\n"
                        f"**Product:** {product['name']}\n"
                        f"**Variant:** {_var_label}\n\n"
                        # f"{_price_line}\n\n"
                        f"How many would you like to order? How many do you need? Type any number of quantities you need in the chat. 🛒"
                    ),
                    "intent": intent.value,
                    "products": products_formatted[:1],
                    "suggestions": ["Cancel"],
                    "session_id": session_id,
                    "metadata": {
                        "flow_state": FlowState.AWAITING_QUANTITY.value,
                        "pending_product_id": product.get("id"),
                        "pending_product_name": product["name"],
                        "pending_variation_id": _resolved_var["id"],
                        "response_time_ms": round(elapsed * 1000),
                    },
                    "flow_state": FlowState.AWAITING_QUANTITY.value,
                    "pagination": default_pagination(page),
                }), 200

            from handlers.chat_utils import build_variant_prompt, _compute_variant_options
            from handlers.chat_utils import (
                self_contained_variation_axis,
                resolve_self_contained_variation,
            )
            # Chip Card: nothing left to ask, but quantity is still unknown —
            # ask for quantity instead of falling through to a variant prompt.
            #
            # The variation MUST be resolved here, not later: the quantity reply
            # is handled by the flow-state machine (prompt_cart_confirmation),
            # which reads pending_variation_id straight from context and never
            # re-enters Step 3.6. Leaving it unset would reach add-to-cart with
            # only a partial attribute set and no variation to pin.
            if self_contained_variation_axis(getattr(entities, "attributes", {}), _sl):
                _sc_variations = [p for p in all_products_raw if p.get("parent_id")]
                if not _sc_variations:
                    _sc_resp = woo_client.execute(endpoints.list_variants(
                        product_id=product.get("id"),
                        per_page=100,
                        description=f"Fetch variations to resolve sample form for '{product['name']}'",
                    ))
                    _sc_variations = _sc_resp.get("data", []) if _sc_resp.get("success") else []

                _sc_vid, _sc_attrs = resolve_self_contained_variation(
                    _sc_variations, getattr(entities, "attributes", {}), _sl
                )
                if not _sc_vid:
                    # The product has no dedicated variation for this sample
                    # form (Elizabeth Mosaic, London): every variation is a
                    # colour, so the colour is still required. Fall through to
                    # the normal prompt rather than suppressing it and leaving
                    # the line with no variation to add to the cart.
                    logger.info(
                        f"Step 5.5: '{product.get('name')}' has no dedicated "
                        f"variation for the named sample form — prompting normally"
                    )
                else:
                    logger.info(
                        f"Step 5.5: self-contained sample form for {product.get('name')} "
                        f"— asking quantity instead of variant | "
                        f"variation_id={_sc_vid} attrs={_sc_attrs}"
                    )
                    elapsed = time.time() - start_time
                    _sc_label = " / ".join(str(v) for v in _sc_attrs.values())
                    _sc_suffix = f" ({_sc_label})" if _sc_label else ""
                    return jsonify({
                        "success": True,
                        "bot_message": (
                            f"Sure, I can order **{product['name']}**{_sc_suffix} for you! "
                            f"How many do you need? Type any number of quantities you need in the chat. 🛒"
                        ),
                        "intent": intent.value,
                        "products": products_formatted[:1],
                        "suggestions": ["Cancel"],
                        "session_id": session_id,
                        "metadata": {
                            "flow_state": FlowState.AWAITING_QUANTITY.value,
                            "pending_product_name": product["name"],
                            "pending_product_id": product.get("id"),
                            "pending_variation_id": _sc_vid,
                            "resolved_attributes": _sc_attrs,
                            "response_time_ms": round(elapsed * 1000),
                        },
                        "flow_state": FlowState.AWAITING_QUANTITY.value,
                        "pagination": default_pagination(page),
                    }), 200
            _variant_options = _compute_variant_options(_raw_for_prompt, getattr(entities, 'attributes', {}), _variations_for_cache, display_to_slug)
            _seeded = _seed_resolved_from_entities(
                entities, _variations_for_cache, _sl, (_raw_for_prompt or {}).get("attributes")
            )
            if _seeded:
                logger.info(f"Step 5.5 (variant prompt): Seeded resolved axes from user input → {_seeded}")
                # The user named a specific axis (e.g. a colour) — show that
                # variation's own image rather than the generic parent shot.
                _variant_images = _variation_images_for_resolved(
                    _variations_for_cache, _seeded, _sl
                )
                if _variant_images:
                    product["images"] = _variant_images

            # The message already named every axis ("Ansel - ANSEL Charcoal /
            # Matte / 12\"x12\"", e.g. a reorder chip). Only the quantity is
            # unknown, so ask for that instead of prompting for a selection the
            # user has already made. pending_variation_id must be set here: the
            # quantity reply is handled by the flow-state machine, which reads it
            # straight from context and never re-enters this step.
            _exact_var = _fully_resolved_variation(
                _variations_for_cache, _seeded, _variant_options, _sl, product.get("name", "")
            )
            if _exact_var:
                elapsed = time.time() - start_time
                if _exact_var.get("stock_status") == "outofstock" or _exact_var.get("in_stock") is False:
                    return jsonify({
                        "success": True,
                        "bot_message": "I'm sorry, but that specific variant is currently out of stock! 😔",
                        "intent": intent.value,
                        "products": products_formatted[:1],
                        "suggestions": ["Show similar products", "Browse categories"],
                        "session_id": session_id,
                        "metadata": {
                            "flow_state": FlowState.IDLE.value,
                            "response_time_ms": round(elapsed * 1000),
                        },
                        "flow_state": FlowState.IDLE.value,
                        "pagination": default_pagination(page),
                    }), 200

                _var_label = " / ".join(_get_safe_options(_exact_var.get("attributes", []), _sl).values())
                logger.info(
                    f"Step 5.5: all variation axes resolved from user input → "
                    f"variation_id={_exact_var.get('id')} ({_var_label}) — asking quantity"
                )
                return jsonify({
                    "success": True,
                    "bot_message": (
                        f"Great choice! Here's what you selected:\n\n"
                        f"**Product:** {product['name']}\n"
                        f"**Variant:** {_var_label}\n\n"
                        f"How many would you like to order? Type any number of quantities you need in the chat. 🛒"
                    ),
                    "intent": intent.value,
                    "products": products_formatted[:1],
                    "suggestions": ["Cancel"],
                    "session_id": session_id,
                    "metadata": {
                        "flow_state": FlowState.AWAITING_QUANTITY.value,
                        "pending_product_id": product.get("id"),
                        "pending_product_name": product["name"],
                        "pending_variation_id": _exact_var["id"],
                        "resolved_attributes": _seeded,
                        "response_time_ms": round(elapsed * 1000),
                    },
                    "flow_state": FlowState.AWAITING_QUANTITY.value,
                    "pagination": default_pagination(page),
                }), 200

            prompt_msg = build_variant_prompt(_raw_for_prompt, product["name"], getattr(entities, 'attributes', {}), _variations_for_cache, display_to_slug, resolved_attr_values=resolved_attr_values)
            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": prompt_msg,
                "intent": intent.value,
                "products": products_formatted[:1],
                "suggestions": ["Cancel"],
                "variant_options": _variant_options,
                "session_id": session_id,
                "metadata": {
                    "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                    "pending_product_id": product.get("id"),
                    "pending_product_name": product["name"],
                    "resolved_attributes": _seeded,
                    "response_time_ms": round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
                "pagination": default_pagination(page),
            }), 200

        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": f"Sure, I can order **{product['name']}** for you! How many do you need? Type any number of quantities you need in the chat. 🛒",
            "intent": intent.value,
            "products": products_formatted[:1],
            "suggestions": ["Cancel"],
            "session_id": session_id,
            "metadata": {
                "flow_state": FlowState.AWAITING_QUANTITY.value,
                "pending_product_name": product["name"],
                "pending_product_id": product.get("id"),
                "response_time_ms": round(elapsed * 1000),
            },
            "flow_state": FlowState.AWAITING_QUANTITY.value,
            "pagination": default_pagination(page),
        }), 200

    if entities.quantity and not order_data and (product.get("type") == "variable" or product.get("variations")):

        if len(_variations_for_cache) == 1:
            _resolved_var = _variations_for_cache[0]
            if _resolved_var.get("stock_status") == "outofstock" or _resolved_var.get("in_stock") is False:
                elapsed = time.time() - start_time
                return jsonify({
                    "success": True,
                    "bot_message": "I'm sorry, but that specific variant is currently out of stock! 😔",
                    "intent": intent.value,
                    "products": products_formatted[:1],
                    "suggestions": ["Show similar products", "Browse categories"],
                    "session_id": session_id,
                    "metadata": {
                        "flow_state": FlowState.IDLE.value,
                        "response_time_ms": round(elapsed * 1000),
                    },
                    "flow_state": FlowState.IDLE.value,
                    "pagination": default_pagination(page),
                }), 200

            _var_label = " / ".join(_get_safe_options(_resolved_var.get("attributes", []), _sl).values())
            _variant_suffix = f" ({_var_label})" if _var_label else ""
            elapsed = time.time() - start_time
            return jsonify({
                "success": True,
                "bot_message": (
                    f"Got it — add **{product['name']}**{_variant_suffix} ×{entities.quantity} to your cart?"
                ),
                "intent": intent.value,
                "products": products_formatted[:1],
                "suggestions": ["Yes, add it", "No thanks"],
                "session_id": session_id,
                "metadata": {
                    "flow_state":           FlowState.AWAITING_CART_CONFIRMATION.value,
                    "pending_product_id":   product.get("id"),
                    "pending_product_name": product["name"],
                    "pending_quantity":     entities.quantity,
                    "pending_variation_id": _resolved_var["id"],
                    "response_time_ms":     round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
                "pagination": default_pagination(page),
            }), 200

        from handlers.chat_utils import build_variant_prompt, _compute_variant_options
        from handlers.chat_utils import self_contained_variation_axis
        # Chip Card (or any self-contained sample form): the remaining axes do
        # not apply, so there is nothing to ask. Fall through to Step 3.6,
        # which resolves the variation from the attributes already given.
        _self_axis = self_contained_variation_axis(getattr(entities, "attributes", {}), _sl)
        if _self_axis:
            logger.info(
                f"Step 5.5: self-contained sample form on '{_self_axis}' for "
                f"{product.get('name')} — skipping variant prompt"
            )
            return None
        _variant_options = _compute_variant_options(_raw_for_prompt, getattr(entities, 'attributes', {}), _variations_for_cache, display_to_slug)
        # Axes the user already stated (e.g. "Adams Beige" → Colors). Returned in
        # metadata so the caller persists them; this keeps the stated color from
        # being re-asked after the remaining axes (Finish/Sample Size) are answered.
        _seeded = _seed_resolved_from_entities(
            entities, _variations_for_cache, _sl, (_raw_for_prompt or {}).get("attributes")
        )
        if _seeded:
            logger.info(f"Step 3.7 (quick): Seeded resolved axes from user input → {_seeded}")

        # Every axis named AND a quantity given — go straight to the cart
        # confirmation instead of prompting for an already-made selection.
        _exact_var = _fully_resolved_variation(
            _variations_for_cache, _seeded, _variant_options, _sl, product.get("name", "")
        )
        if _exact_var:
            elapsed = time.time() - start_time
            if _exact_var.get("stock_status") == "outofstock" or _exact_var.get("in_stock") is False:
                return jsonify({
                    "success": True,
                    "bot_message": "I'm sorry, but that specific variant is currently out of stock! 😔",
                    "intent": intent.value,
                    "products": products_formatted[:1],
                    "suggestions": ["Show similar products", "Browse categories"],
                    "session_id": session_id,
                    "metadata": {
                        "flow_state": FlowState.IDLE.value,
                        "response_time_ms": round(elapsed * 1000),
                    },
                    "flow_state": FlowState.IDLE.value,
                    "pagination": default_pagination(page),
                }), 200

            _var_opts = _get_safe_options(_exact_var.get("attributes", []), _sl)
            # An "Any" axis has no value on the variant — show the one chosen.
            _var_label = " / ".join(
                list(_var_opts.values())
                + [v for k, v in _seeded.items() if k not in _var_opts and v]
            )
            _variant_suffix = f" ({_var_label})" if _var_label else ""
            _variant_images = _variation_images_for_resolved(_variations_for_cache, _seeded, _sl)
            if _variant_images:
                product["images"] = _variant_images
            logger.info(
                f"Step 3.7 (quick): all variation axes resolved from user input → "
                f"variation_id={_exact_var.get('id')} ({_var_label}) — confirming cart"
            )
            return jsonify({
                "success": True,
                "bot_message": (
                    f"Got it — add **{product['name']}**{_variant_suffix} ×{entities.quantity} to your cart?"
                ),
                "intent": intent.value,
                "products": products_formatted[:1],
                "suggestions": ["Yes, add it", "No thanks"],
                "session_id": session_id,
                "metadata": {
                    "flow_state":           FlowState.AWAITING_CART_CONFIRMATION.value,
                    "pending_product_id":   product.get("id"),
                    "pending_product_name": product["name"],
                    "pending_quantity":     entities.quantity,
                    "pending_variation_id": _exact_var["id"],
                    "resolved_attributes":  _seeded,
                    "response_time_ms":     round(elapsed * 1000),
                },
                "flow_state": FlowState.AWAITING_CART_CONFIRMATION.value,
                "pagination": default_pagination(page),
            }), 200

        prompt_msg = build_variant_prompt(_raw_for_prompt, product["name"], getattr(entities, 'attributes', {}), _variations_for_cache, display_to_slug, resolved_attr_values=resolved_attr_values)
        elapsed = time.time() - start_time
        return jsonify({
            "success": True,
            "bot_message": prompt_msg,
            "intent": intent.value,
            "products": products_formatted[:1],
            "suggestions": ["Cancel"],
            "variant_options": _variant_options,
            "session_id": session_id,
            "metadata": {
                "flow_state":           FlowState.AWAITING_VARIANT_SELECTION.value,
                "pending_product_id":   product.get("id"),
                "pending_product_name": product["name"],
                "pending_quantity":     entities.quantity,
                "resolved_attributes":  _seeded,
                "response_time_ms":     round(elapsed * 1000),
            },
            "flow_state": FlowState.AWAITING_VARIANT_SELECTION.value,
            "pagination": default_pagination(page),
        }), 200

    return None