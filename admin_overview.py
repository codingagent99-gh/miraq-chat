"""
admin_overview.py: the numbers on the admin's Home page.

    numbers()     chats of the last 7 or 30 days (the store's own days)
    knowledge()   what the chat answers from: products, policies, pages, documents

Chats are deleted after 30 days (purge_chat_history.py), so there is nothing
older to count. Message text and metadata are encrypted; only plain columns
are used here (role, intent, created_at, channel).

A conversation counts on every day the shopper wrote in it, not on the day it
was created: Instagram and WhatsApp keep one ongoing conversation per person.
So the per-day figures can add up to more than the total, which counts each
conversation once.
"""

from datetime import datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy import DateTime, case, cast, func
from sqlalchemy.dialects.postgresql import ARRAY, array

import store_timezone
from chat_logger import get_logger
from models import db, Conversation, Message

logger = get_logger("miraq_chat")

CHANNELS = ("website", "instagram", "whatsapp")
TOPICS_SHOWN = 5
PERSON = "person"

# topic -> the intents saved on MiraQ's replies. Anything not listed (greetings,
# errors, the steps of a guided flow) isn't a topic.
_TOPICS = {
    "products": (
        "product_list", "product_search", "product_by_tag", "product_catalog", "product_types",
        "product_by_collection", "product_quick_ship", "related_products", "similar_products",
        "category_browse", "category_list", "filter_by_attribute", "filter", "browse", "most_popular",
    ),
    "product_details": ("product_detail", "product_attribute_info", "product_variations"),
    "orders": (
        "order_tracking", "order_status", "order_history", "last_order", "HISTORICAL_SEARCH",
    ),
    "cart": (
        "add_to_cart", "view_cart", "remove_from_cart", "update_cart_qty", "checkout",
        "place_order", "quick_order", "order_item", "bulk_order", "reorder",
    ),
    "discounts": ("discount_inquiry", "bulk_discount", "clearance_products", "promotions"),
    "policies": ("document_question",),
    PERSON: ("human_handoff",),
}


def _days(tenant, count: int, now: Optional[datetime] = None):
    """The last `count` days up to today, and the moment each one starts."""
    tz = store_timezone.of(tenant.features)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    dates = [today - timedelta(days=n) for n in range(count - 1, -1, -1)]
    return dates, [datetime.combine(d, time.min, tzinfo=tz) for d in dates]


def _payload(dates, per_day, conversations=0, replies=0, topics=None) -> dict:
    topics = topics or {}
    ranked = sorted(topics.items(), key=lambda kv: (-kv[1], kv[0]))[:TOPICS_SHOWN]
    return {
        "conversations": conversations,
        "replies": replies,
        "asked_for_person": topics.get(PERSON, 0),
        "per_day": [{"date": d.isoformat(), "conversations": per_day.get(i, 0)}
                    for i, d in enumerate(dates, start=1)],
        "topics": [{"topic": t, "conversations": n} for t, n in ranked],
    }


def no_numbers(tenant, days: int) -> dict:
    """The same shape with nothing in it, for a store that has no database yet."""
    dates, _starts = _days(tenant, days)
    return _payload(dates, {})


def numbers(tenant, days: int, channel: Optional[str] = None) -> dict:
    """Must run after routes.shopify_admin._bind_store_db (or bind_tenant_db)."""
    dates, starts = _days(tenant, days)

    def messages(role, *columns):
        q = db.session.query(*columns).filter(Message.role == role, Message.created_at >= starts[0])
        if channel:
            q = q.join(Conversation, Conversation.id == Message.conversation_id)\
                 .filter(Conversation.channel == channel)
        return q

    # Conversations the shopper wrote in: in all, and per day. width_bucket
    # gives each message the number of its day (1 = the first).
    chats = func.count(func.distinct(Message.conversation_id))
    total = messages("user", chats).scalar() or 0
    day = func.width_bucket(Message.created_at, cast(array(starts), ARRAY(DateTime(timezone=True))))
    per_day = dict(messages("user", day, chats).group_by(day).all())

    # Only replies in those conversations, so no topic can exceed the total.
    asked = messages("user", Message.conversation_id).distinct().scalar_subquery()
    replies = messages("bot", func.count(Message.id)).filter(Message.conversation_id.in_(asked)).scalar() or 0
    topic = case(*[(Message.intent.in_(intents), name) for name, intents in _TOPICS.items()], else_=None)
    topics = dict(messages("bot", topic, chats)
                  .filter(Message.conversation_id.in_(asked), topic.isnot(None))
                  .group_by(topic).all())
    return _payload(dates, per_day, total, replies, topics)


def knowledge(tenant) -> dict:
    """What the chat answers from. A part that can't be read is None, so the
    page can leave it out instead of showing 0."""
    out = {"products": None, "products_updated_at": None, "policies": None, "pages": None, "documents": None}
    for part in (_products, _store_info, _documents):
        try:
            out.update(part(tenant))
        except Exception as e:
            logger.warning(f"admin overview: {part.__name__} unavailable | "
                           f"tenant={tenant.tenant_id} | {type(e).__name__}: {e}")
    return out


def _products(tenant) -> dict:
    """From the catalog in memory, else the saved snapshot. Never fetches the catalog."""
    from store_registry import get_tenant_registry
    from tenant_snapshot_store import snapshot_store
    tenant_id = str(tenant.tenant_id)
    registry = get_tenant_registry()
    loader = dict(registry.resident_loaders()).get(tenant_id) if registry is not None else None
    if loader is not None:
        products = len(loader.products)
    else:
        snapshot = snapshot_store.load(tenant_id)
        if snapshot is None:
            return {}
        products = len(snapshot.get("products") or [])
    # The snapshot is saved after every catalog load and product update.
    saved = snapshot_store.mtime(tenant_id) or getattr(loader, "_last_loaded", None)
    return {
        "products": products,
        "products_updated_at": datetime.fromtimestamp(saved, tz=timezone.utc).isoformat() if saved else None,
    }


def _store_info(tenant) -> dict:
    """The policies and pages picked in Store Info that have been read. One
    picked for two topics counts once."""
    if not tenant.db_name:
        return {}
    from store_docs.storage import _engine, _table, ensure_table
    if not ensure_table(tenant):
        return {}
    t = _table()
    with _engine(tenant).connect() as conn:
        urls = {r.url for r in conn.execute(db.select(t.c.url))}
    policies = sum(1 for u in urls if "/policies/" in u)
    return {"policies": policies, "pages": len(urls) - policies}


def _documents(tenant) -> dict:
    if not tenant.db_name:
        return {}
    from store_docs import uploads
    return {"documents": uploads.usage(tenant)["files"]}
