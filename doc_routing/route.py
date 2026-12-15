"""
doc_routing/route.py — Step 3.5 of chat(): does this message belong to a
document or to the normal shopping flow?

Called once per message, after the existing classifier (Step 3) and before
the LLM fallback (Step 4). Returns a response to send, or None to let the
message carry on exactly as it would without this feature.

Order:
  1. Switch (per store, tenants.features["doc_routing"]): off -> None at once.
  2. Left alone, always: messages inside a flow (cart, variant, checkout,
     bulk…) and anything the existing classifier confidently reads as an
     order / cart / account / handoff / greeting action.
  3. Scores, both from the store's own data with one embedding model:
       d = similarity to the best document passage (our docs + the store's)
       s = similarity to the best catalog phrase
     and the store's learned threshold / band / floor (calibrate.py).
  4. Decision on x = d - s:
       max(d, s) < floor     neither      -> None (normal flow / its fallback)
       x > threshold + band  document     -> quote it; "both" (ask the shopper)
                                             when the classifier also found
                                             catalog products/categories/attributes
       x < threshold - band  products     -> None (normal flow)
       otherwise             unsure       -> Mistral (tiebreak.py) decides
  5. shadow: log what would have happened, return None.
  6. on, document or both: Mistral picks what to quote from the top 3
     passages, down to the lines (pick.py) — the best-scoring one can be a
     passage that only mentions the topic. None answers -> say so and offer
     a person ("both": the shopping flow answers instead). A question about a
     whole document -> a menu of its sections (more.py).

Never raises: any error is logged and the message carries on as normal.
"""

from __future__ import annotations

from chat_logger import get_logger
from doc_routing import choice as choice_mod
from doc_routing.config import mode_for

logger = get_logger("miraq_chat")


def _action_intents():
    from models import Intent
    names = ("ORDER_TRACKING", "ORDER_STATUS", "PLACE_ORDER", "ORDER_HISTORY", "LAST_ORDER",
             "REORDER", "ORDER_ITEM", "QUICK_ORDER", "HISTORICAL_SEARCH", "PRODUCT_VARIATIONS",
             "UPDATE_CUSTOMER", "FETCH_CUSTOMER", "ADD_TO_CART", "VIEW_CART", "REMOVE_FROM_CART",
             "UPDATE_CART_QTY", "CHECKOUT", "BULK_ORDER", "HUMAN_HANDOFF", "GREETING")
    return {getattr(Intent, n) for n in names if hasattr(Intent, n)}


def _routable_states():
    from conversation_flow import FlowState
    return {FlowState.IDLE, FlowState.AWAITING_ANYTHING_ELSE, FlowState.SHOWING_RESULTS}


def _catalog_hits(entities) -> bool:
    return bool(getattr(entities, "product_name", None) or getattr(entities, "product_ids", None)
                or getattr(entities, "target_category_slugs", None)
                or getattr(entities, "attr_tag_or_pairs", None))


def decide(d: float, s: float, cal, catalog_hits: bool) -> str:
    """document | both | products | neither | unsure."""
    if max(d, s) < cal.floor:
        return "neither"
    x = d - s
    if x > cal.threshold + cal.band:
        return "both" if catalog_hits and s >= cal.floor else "document"
    if x < cal.threshold - cal.band:
        return "products"
    return "unsure"


def _hidden_for(ctx, message: str):
    """Passages the router must skip for this message: those of a deleted
    document (ctx.hidden_units), plus our own documents unless the shopper is
    asking about us — otherwise the store's documents answer (a store's
    privacy question gets the store's policy, not MiraQ's)."""
    from doc_routing.miraq_docs import DEFAULT_ASKED_AS, asks_about, names_by_key
    names = names_by_key()
    hidden = set(ctx.hidden_units)
    asked: dict = {}
    for i, u in enumerate(ctx.docs.units):
        if u.source != "miraq":
            continue
        key = u.key.split(":")[1]
        if key not in asked:
            asked[key] = asks_about(message, names.get(key, DEFAULT_ASKED_AS))
        if not asked[key]:
            hidden.add(i)
    return frozenset(hidden)


def _picked(tenant, ctx, message: str, match):
    """What to quote: ("lines", match with its run), ("none", None) when no
    passage answers, or ("document", match) for a question about the whole
    document. Mistral chooses among the top 3 (pick.py); LLM off or failed ->
    the best-scoring passage and its scores' run, as before."""
    from doc_routing import pick as pk
    from doc_routing import tiebreak as tb
    candidates = (match,) + tuple(match.others)
    keys = tuple(c.unit.key for c in candidates)
    memo_key = ("pick", getattr(tenant, "db_name", None) or getattr(tenant, "license_id", None),
                ctx.doc_key, ctx.hidden_units, keys, tb.normalise(message))
    choice = pk.remembered(memo_key)
    how = "llm, remembered"
    if choice is None:
        choice, how = pk.pick(message, candidates), "llm"
        if choice is not None:
            pk.remember(memo_key, choice)
    if choice is None:
        logger.info(f"DocRoute[on]: passage kept (llm unavailable) | {keys[0]} pieces={match.span[:2]}")
        return "lines", match
    if choice.kind == "none":
        logger.info(f"DocRoute[on]: passage none answers ({how}) | candidates={list(keys)}")
        return "none", None
    picked = candidates[choice.passage]
    if choice.kind == "document":
        logger.info(f"DocRoute[on]: whole document {picked.unit.doc_title!r} ({how}) | "
                    f"candidates={list(keys)}")
        return "document", picked
    if choice.first >= 0:
        picked = picked.with_run(choice.first, choice.last)
    logger.info(f"DocRoute[on]: passage {picked.unit.key} pieces={picked.span[:2]} ({how}) | "
                f"candidates={list(keys)}")
    return "lines", picked


def _sections_of(ctx, unit, hidden) -> list:
    """The document's passages, in order, for a menu: [(index, unit)]."""
    prefix = unit.key.rsplit(":", 1)[0] + ":"
    return [(i, u) for i, u in enumerate(ctx.docs.units)
            if u.key.startswith(prefix) and i not in hidden]


def route_documents(*, tenant, store_loader, conversation, message, intent, entities, confidence,
                    flow_state, page, start_time):
    try:
        from store_registry import get_tenant_features
        mode = mode_for(get_tenant_features() or tenant, tenant)
    except Exception:
        mode = "off"
    if mode == "off":
        return None
    try:
        from conversation_flow import LOW_CONFIDENCE_THRESHOLD
        if flow_state not in _routable_states():
            return None
        if intent in _action_intents() and confidence >= LOW_CONFIDENCE_THRESHOLD:
            return None

        from doc_routing.context import FIRST_BUILD_WAIT_S, get_context
        ctx = get_context(tenant, store_loader, wait_s=FIRST_BUILD_WAIT_S)
        if ctx is None:
            logger.info(f"DocRoute[{mode}]: skipped — store index not ready yet")
            return None

        from utils.embed_client import embed_query
        q_vec = embed_query(message)
        if q_vec is None:
            return None

        match = ctx.docs.best(message, q_vec, hidden_units=_hidden_for(ctx, message))
        s, cat_top = ctx.catalog.best(q_vec)
        d = match.d if match else 0.0
        cal = ctx.calibration
        decision = decide(d, s, cal, _catalog_hits(entities))
        reason = "scores"
        if decision == "unsure":
            from doc_routing import tiebreak as tb
            # Same store index + same message (case and spacing ignored) ->
            # the verdict given last time (tiebreak.py).
            memo_key = (getattr(tenant, "db_name", None) or getattr(tenant, "license_id", None),
                        ctx.doc_key, ctx.catalog_key, ctx.hidden_units, tb.normalise(message))
            remembered = tb.remembered(memo_key)
            if remembered is not None:
                decision, reason = remembered, "llm, remembered"
            else:
                verdict = tb.tiebreak(message, match.top_titles if match else [], cat_top)
                if verdict is not None:
                    tb.remember(memo_key, verdict)
                decision, reason = verdict or "products", "llm"

        logger.info(
            f"DocRoute[{mode}]: {decision} ({reason}) | d={d:.3f} s={s:.3f} x={d - s:+.3f} "
            f"threshold={cal.threshold:.3f}±{cal.band:.3f} floor={cal.floor:.3f} | "
            f"classifier={getattr(intent, 'value', intent)}@{confidence:.2f} | "
            f"passage={match.unit.key if match else None} | catalog={cat_top[:1]}"
        )
        if mode != "on" or match is None or decision not in ("document", "both"):
            return None

        from handlers.document_handler import answer_body, choice_body, menu_body, not_found_body, respond
        kind, picked = _picked(tenant, ctx, message, match)
        if kind == "none":                  # none of the top passages answers it
            if decision == "both":          # products are the other reading: the shopping flow answers
                return None
            return respond(conversation, page, start_time, not_found_body(match))
        body = None
        if kind == "document":
            sections = _sections_of(ctx, picked.unit, _hidden_for(ctx, message))
            if len(sections) > 1:
                body = menu_body(picked.unit.doc_title, [u for _, u in sections])
            else:                           # one section only: quote it, with Show more
                picked = picked.whole()
        match = picked
        body = body or answer_body(match)
        if decision == "document":
            return respond(conversation, page, start_time, body)
        if decision == "both":
            conversation.context_data = choice_mod.stash(conversation.context_data, message, body)
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(conversation, "context_data")
            return respond(conversation, page, start_time, choice_body(match))
        return None
    except Exception as e:
        logger.warning(f"DocRoute[{mode}]: error, message left to the normal flow | "
                       f"{type(e).__name__}: {e}", exc_info=True)
        return None
