"""
routes/channel.py — chat API for messaging channels (WhatsApp, Instagram),
multi-tenant.

Two surfaces, both server-to-server, both authenticated with the shared
secret in X-MiraQ-Channel-Key (app_config.CHANNEL_API_KEY):

  POST   /chat/channel          run one chat turn, return Send-API messages
  GET    /channel-connections   list a store's connected accounts
  POST   /channel-connections   link a WhatsApp number / IG account to a store
  DELETE /channel-connections   unlink one
  GET    /channel-connections/token          the token to reply with (Instagram, and
                                             WhatsApp numbers connected through
                                             Embedded Signup)
  POST   /channel-connections/token-invalid  Meta rejected that token (error 190)

CHANNEL SETTINGS
    The merchant's switches on the connection (ChannelConnection.settings)
    are honoured before a turn runs, on Instagram and WhatsApp. A message they
    rule out gets 200 with "skipped": "<reason>" and no messages; the webhook
    service sends nothing.
        ai_replies off   -> skipped "ai_paused" (Instagram's admin has this switch)
        text_only on     -> a message with no letters or digits is skipped "no_text"
                            (off by default: emoji-only messages are answered)

TENANT RESOLUTION
    Both paths are exempt from store_registry's X-MiraQ-License-Id resolution.
    /chat/channel resolves the store from the account the customer messaged:

        (channel, channel_account_id) -> channel_connections -> tenants

    then binds it with bind_tenant_db(), exactly as the Shopify webhooks do.
    The caller never names a tenant, so it cannot aim a turn at a store that
    has not connected that account.

    Tenant status is decided by the inner /chat turn, which goes through the
    normal resolver: a warming store answers "still setting up", an expired
    licence is downgraded to free there. Only a store that is outright
    inactive is stopped here, with no messages — its customers should hear
    nothing rather than an error.

HOW THE TURN IS RUN
    chat() reads flask.request throughout, so it is dispatched in-process
    against a synthetic request inside a FRESH app context: its own flask.g
    and its own SQLAlchemy session, as if it had arrived over HTTP. The
    synthetic request carries the tenant's licence id, so store_registry
    resolves it like any widget request — store loader, per-tenant database
    and daily quota all apply unchanged.

SESSIONS
    One conversation per (channel, user_id). The id needs no tenant in it:
    conversations live in each tenant's own database, so the same customer
    messaging two stores lands in two different databases.

FEATURE GATE
    If tenant.features has a "channels" list, only the channels in it are
    served (e.g. ["whatsapp"]). With no "channels" key, all are allowed.

FILES AND STORE ADMINS (WhatsApp)
    A document the customer sent comes as
        "attachment": {"type": "document", "filename", "mime_type", "content_b64"}
    with "message" empty (the webhook service downloads it from Meta). Before
    the normal chat, channel_admin.handle() answers store admins: "admin",
    "export reply text", a reply text file, SAVE/CANCEL after one, "admin sign
    out" (see channel_admin.py). Anything it doesn't take goes to the chat as
    usual; a file from anyone else gets "I can only read text messages here."
"""

import hmac
import json
import os
import time
import uuid

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy.orm.attributes import flag_modified

from app_config import CHANNEL_API_KEY, CHANNEL_MAX_PRODUCT_CARDS
from channels import RENDERERS, SUPPORTED_CHANNELS, decode_reply_id
from channels import cart as cart_mod
from channels.common import build_turn
from chat_logger import get_logger
from models import db, ChannelConnection, Conversation, Message, Tenant
from store_registry import bind_tenant_db, get_tenant_registry
from identity import CHANNEL_ENVIRON_KEY
import channel_admin
import channel_link
import miraq_trace
import woo_client
from reply_texts import reply_text

logger = get_logger("miraq_chat")

channel_bp = Blueprint("channel", __name__)

# Fixed namespace: changing it orphans every existing channel conversation.
_SESSION_NAMESPACE = uuid.UUID("6f1c2a9e-3b7d-4c55-9a2e-6d0f5b8e41c7")

# No identity is accepted from the caller: not role/email (they unlock rep and
# admin flows) and, since channel sign-in, not customer_id either. Who a
# channel user is comes only from channel_links — a verified, one-time sign-in
# with the store's own login (Shopify, or the WooCommerce site through the
# plugin; channel_link.py).
_ALLOWED_CONTEXT_KEYS = ()


# Statuses the inner /chat turn knows how to answer (see store_registry).
_SERVABLE_STATUSES = frozenset({"active", "warming", "provision_failed"})


# ── helpers ──────────────────────────────────────────────────────────────────

def _error(status: int, code: str, message: str):
    return jsonify({"success": False, "error": {"code": code, "message": message}}), status


def _authorized() -> bool:
    if not CHANNEL_API_KEY:
        return False
    supplied = request.headers.get("X-MiraQ-Channel-Key", "")
    return hmac.compare_digest(supplied.encode(), CHANNEL_API_KEY.encode())


def _session_id_for(channel: str, user_id: str) -> uuid.UUID:
    return uuid.uuid5(_SESSION_NAMESPACE, f"{channel}:{user_id}")


def _norm_channel(value) -> str:
    return str(value or "").strip().lower()


def _last_user_message(session_id: uuid.UUID) -> str:
    msg = (
        Message.query
        .filter_by(conversation_id=session_id, role="user")
        .order_by(Message.id.desc())
        .first()
    )
    return msg.content if msg else ""


def _dispatch_chat(body: dict, session_id: uuid.UUID, license_id: str,
                   channel: str, channel_user_id: str, customer_id: str, token: str = ""):
    """Run POST /chat in-process for this tenant. Returns (status_code, json_dict).

    /chat ignores identity in the body (identity.py). The verified customer
    (from channel_links, or "" for a guest), WooCommerce's chat token and the
    channel user travel on the in-process request's environ, which an HTTP
    client cannot set.
    """
    app = current_app._get_current_object()
    remote_addr = request.remote_addr or ""
    with app.app_context():
        with app.test_request_context(
            "/chat",
            method="POST",
            json=body,
            headers={
                "X-MiraQ-Session": str(session_id),
                "X-MiraQ-License-Id": license_id,
            },
            environ_base={
                "REMOTE_ADDR": remote_addr,
                CHANNEL_ENVIRON_KEY: {
                    "customer_id": str(customer_id or ""),
                    "channel": channel,
                    "channel_user_id": channel_user_id,
                    "token": token or "",
                },
            },
        ):
            resp = app.full_dispatch_request()
            return resp.status_code, (resp.get_json(silent=True) or {})


def _bind_resident_loader(tenant) -> None:
    """
    Expose the tenant's StoreLoader on the OUTER request so the renderers get
    this store's currency symbol. Resident-only: the inner turn has just
    built or touched it, so this is a cache hit and never triggers a rebuild.
    """
    registry = get_tenant_registry()
    if registry is None:
        g.store_loader = None
        return
    g.store_loader = dict(registry.resident_loaders()).get(str(tenant.tenant_id))


# ── Cart buttons ─────────────────────────────────────────────────────────────
# The widget's cart actions run in a browser cart a channel user does not have
# (see channels/cart.py), so the lines are kept in the conversation's
# context_data and handed to the store in a cart link: a Shopify cart
# permalink, or the WooCommerce plugin's cart link (plugin 1.0.18+).

def _shopify_base(tenant) -> str:
    """The Shopify store's primary domain from its loaded catalog (the loader
    bound by _bind_resident_loader), else the install domain."""
    loader = getattr(g, "store_loader", None)
    if loader is not None and str(getattr(loader, "tenant_id", "")) == str(tenant.tenant_id):
        base = getattr(loader, "storefront_base", None)
        if callable(base) and base():
            return base()
    domain = str(tenant.shopify_domain or "").strip().strip("/")
    return f"https://{domain}" if domain else ""


def _store_url(tenant) -> str:
    """Storefront base URL for the cart buttons; "" when the store has none
    (a WooCommerce store whose plugin doesn't build carts from links)."""
    if (tenant.ecommerce_backend or "") == "woocommerce":
        return cart_mod.woo_cart_base(tenant)
    if (tenant.ecommerce_backend or "") != "shopify":
        return ""
    return _shopify_base(tenant)


def _sync_cart(session_id: uuid.UUID, actions, platform: str = "shopify"):
    """
    Record this turn's add-to-cart actions (SHOPIFY_ADD_TO_CART, or
    WooCommerce's ADD_TO_CART) and return the shopper's ChannelCart, or None
    when it cannot be read or saved (the renderer then ignores cart actions
    rather than send a link for the wrong items).
    """
    woo = platform == "woocommerce"
    try:
        conv = db.session.get(Conversation, session_id)
        if conv is None:
            return None
        # The inner turn committed from its own session; drop our stale copy.
        db.session.refresh(conv)
        ctx = dict(conv.context_data or {})
        raw = ctx.get(cart_mod.CART_CONTEXT_KEY)
        lines = cart_mod.normalize_woo(raw) if woo else cart_mod.normalize(raw)
        changed, rejected = (cart_mod.add_woo_lines if woo else cart_mod.add_lines)(lines, actions)
        if changed:
            conv.context_data = {**ctx, cart_mod.CART_CONTEXT_KEY: lines}
            flag_modified(conv, "context_data")
            db.session.commit()
        return cart_mod.ChannelCart(lines=lines, rejected=rejected)
    except Exception:
        db.session.rollback()
        logger.error("POST /chat/channel | cart sync failed", exc_info=True)
        return None


# ── Human handoff: a person replies in the same chat ─────────────────────────
# /chat answers a handoff request the widget's way (a WhatsApp click-to-chat
# card, or "can't connect you" when that is off). On these channels the
# merchant's team replies inside the same DM thread, so the turn is replaced
# with that message instead. MiraQ keeps answering later messages as usual.
_IN_CHAT_HANDOFF_CHANNELS = {"instagram": "Instagram"}
# metadata.handoff for a handoff request; "resumed" is the "Continue here" chip.
_HANDOFF_REQUEST_STATES = frozenset({"whatsapp", "unavailable"})


def _is_handoff_request(data: dict) -> bool:
    return (data.get("intent") == "human_handoff"
            and (data.get("metadata") or {}).get("handoff") in _HANDOFF_REQUEST_STATES)


def _account_handle(connection) -> str:
    name = str(getattr(connection, "display_name", "") or "").strip()
    if not name or " " in name:
        return name
    return name if name.startswith("@") else f"@{name}"


def _support_url(tenant) -> str:
    """tenant.features["support_url"]; else the Shopify store's contact page."""
    url = str((tenant.features or {}).get("support_url") or "").strip()
    if url.lower().startswith(("https://", "http://")):
        return url
    if not str(tenant.shopify_domain or "").strip():
        return ""
    base = _shopify_base(tenant)
    return f"{base}/pages/contact" if base else ""


def _in_chat_handoff(data: dict, channel: str, connection, tenant) -> dict:
    handle = _account_handle(connection)
    url = _support_url(tenant)
    text = reply_text("support.transfer_channel", for_handle=f' for {handle}' if handle else '', channel=_IN_CHAT_HANDOFF_CHANNELS[channel])
    if url:
        text += " " + reply_text("support.more_details_channel", url=url)
    return {
        **data,
        "bot_message": text,
        "products":    [],
        "actions":     [],
        "suggestions": [],
        "metadata":    {**(data.get("metadata") or {}), "handoff": "in_chat"},
    }


# ── Payload logging ──────────────────────────────────────────────────────────
# Every /chat/channel call logs what came in and what went back:
#
#   [channel] IN  | req=3f2a... | from=1.2.3.4 | key=ok | body={"channel": "instagram", ...}
#   [channel] OUT | req=3f2a... | status=200 | 812ms | body={"messages": [...], ...}
#
# Same req id on both lines; grep it to see one turn. Logged on EVERY path
# (bad key, unknown account, errors), so a call that "did nothing" still
# shows up. The channel key itself is never logged, only whether it matched.
#
#   CHANNEL_LOG_PAYLOADS=false      turn it off
#   CHANNEL_LOG_MAX_CHARS=4000      longer bodies are cut, with the full size noted

CHANNEL_LOG_PAYLOADS = os.getenv("CHANNEL_LOG_PAYLOADS", "true").strip().lower() not in ("0", "false", "no", "off")
CHANNEL_LOG_MAX_CHARS = int(os.getenv("CHANNEL_LOG_MAX_CHARS", "4000"))


def _clip(text: str) -> str:
    text = (text or "").replace("\r", " ").replace("\n", " ")
    if len(text) <= CHANNEL_LOG_MAX_CHARS:
        return text
    return f"{text[:CHANNEL_LOG_MAX_CHARS]}... [cut, {len(text)} chars total]"


def _body_for_log(raw: str) -> str:
    """Compact JSON when the body parses (Unicode kept readable), raw text otherwise."""
    try:
        return _clip(json.dumps(json.loads(raw), ensure_ascii=False, separators=(", ", ": ")))
    except (ValueError, TypeError):
        return _clip(raw) or "<empty>"


# ── POST /chat/channel ───────────────────────────────────────────────────────

# A file larger than the admin import takes (base64 is 4/3 of the bytes).
_MAX_ATTACHMENT_B64 = 1024 * 1024 * 4 // 3 + 16


def _attachment(body: dict):
    """(bytes, filename, too_big) for a sent document, else (None, "", False).
    Raises ValueError for a malformed one."""
    att = body.get("attachment")
    if att is None:
        return None, "", False
    if not isinstance(att, dict) or att.get("type") != "document" \
            or not isinstance(att.get("content_b64"), str):
        raise ValueError("attachment must be {type: document, filename, mime_type, content_b64}")
    filename = str(att.get("filename") or "").strip()[:255]
    encoded = att["content_b64"]
    if len(encoded) > _MAX_ATTACHMENT_B64:
        return b"", filename, True
    import base64
    import binascii
    try:
        return base64.b64decode(encoded, validate=True), filename, False
    except (binascii.Error, ValueError):
        raise ValueError("attachment content_b64 is not valid base64")


def _admin_reply(channel: str, user_id: str, session_id, tenant, messages, start_time):
    elapsed = round((time.time() - start_time) * 1000)
    logger.info(f"POST /chat/channel | tenant={tenant.tenant_id} | {channel} | "
                f"session={session_id} | intent=channel_admin | messages={len(messages)} | {elapsed}ms")
    return jsonify({"success": True, "channel": channel, "user_id": user_id,
                    "session_id": str(session_id), "intent": "channel_admin",
                    "messages": messages}), 200


def _skipped(channel: str, user_id: str, account_id: str, reason: str):
    """A message the merchant's settings rule out: no reply, not an error."""
    logger.info(f"POST /chat/channel | skipped={reason} | {channel}:{account_id}")
    return jsonify({"success": True, "channel": channel, "user_id": user_id,
                    "skipped": reason, "messages": []}), 200


@channel_bp.route("/chat/channel", methods=["POST"])
def channel_chat():
    if not CHANNEL_LOG_PAYLOADS:
        return _channel_chat()

    req_id = uuid.uuid4().hex[:8]
    started = time.time()
    logger.info(
        f"[channel] IN  | req={req_id} | from={request.headers.get('X-Forwarded-For') or request.remote_addr} | "
        f"key={'ok' if _authorized() else ('missing' if not request.headers.get('X-MiraQ-Channel-Key') else 'WRONG')} | "
        f"body={_body_for_log(request.get_data(as_text=True))}"
    )
    try:
        rv = _channel_chat()
    except Exception:
        logger.error(f"[channel] OUT | req={req_id} | crashed after {round((time.time() - started) * 1000)}ms",
                     exc_info=True)
        raise

    resp, status = (rv[0], rv[1]) if isinstance(rv, tuple) else (rv, getattr(rv, "status_code", 200))
    logger.info(
        f"[channel] OUT | req={req_id} | status={status} | {round((time.time() - started) * 1000)}ms | "
        f"body={_body_for_log(resp.get_data(as_text=True))}"
    )
    return rv


def _channel_chat():
    start_time = time.time()

    if not _authorized():
        logger.warning("POST /chat/channel | unauthorized")
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")

    body = request.get_json(silent=True) or {}
    channel = _norm_channel(body.get("channel"))
    account_id = str(body.get("channel_account_id") or "").strip()
    user_id = str(body.get("user_id") or "").strip()

    if channel not in SUPPORTED_CHANNELS:
        return _error(400, "INVALID_CHANNEL", f"channel must be one of: {', '.join(sorted(SUPPORTED_CHANNELS))}")
    if not account_id:
        return _error(400, "MISSING_CHANNEL_ACCOUNT_ID", "channel_account_id is required.")
    if not user_id:
        return _error(400, "MISSING_USER_ID", "user_id is required.")

    # ── Resolve the store from the account that was messaged ──
    connection = ChannelConnection.query.filter_by(
        channel=channel, external_account_id=account_id
    ).first()
    if connection is None or not connection.is_active:
        logger.warning(f"POST /chat/channel | unknown or disabled account | {channel}:{account_id}")
        return _error(404, "UNKNOWN_CHANNEL_ACCOUNT", "This account is not connected to any store.")

    tenant = db.session.get(Tenant, connection.tenant_id)
    if tenant is None or tenant.status not in _SERVABLE_STATUSES:
        logger.warning(
            f"POST /chat/channel | store not servable | {channel}:{account_id} | "
            f"status={getattr(tenant, 'status', None)}"
        )
        return _error(403, "TENANT_INACTIVE", "The store for this account is not active.")
    if not tenant.license_id:
        return _error(409, "TENANT_NOT_ADDRESSABLE", "The store for this account has no licence id.")

    enabled = (tenant.features or {}).get("channels")
    if isinstance(enabled, list) and channel not in enabled:
        return _error(403, "CHANNEL_NOT_ENABLED", f"{channel} is not enabled for this store.")

    # The merchant's switches (CHANNEL SETTINGS above).
    settings = connection.get_settings()
    if settings and not settings["ai_replies"]:
        return _skipped(channel, user_id, account_id, "ai_paused")

    # Per-tenant models (Conversation, Message) now read that store's database.
    bind_tenant_db(tenant)
    channel_link.ensure_tables(tenant)

    session_id = _session_id_for(channel, user_id)

    # ── Resolve the message: a tapped reply wins over the echoed title text ──
    message = str(body.get("message") or "").strip()
    page = 1
    reply_message, reply_page = decode_reply_id(str(body.get("reply_id") or ""))
    if reply_page is not None:
        message = _last_user_message(session_id)
        page = reply_page
        if not message:
            return _error(409, "NOTHING_TO_PAGINATE", "No previous query for this user.")
    elif reply_message:
        message = reply_message

    try:
        file_bytes, filename, file_too_big = _attachment(body)
    except ValueError as e:
        return _error(400, "INVALID_ATTACHMENT", str(e))
    has_file = file_bytes is not None

    # ── Store admins (channel_admin.py), before anything else answers ──
    if channel_admin.wants(channel, message, has_file):
        admin_messages = channel_admin.handle(tenant, channel, user_id, message,
                                              file_bytes, filename, file_too_big)
        if admin_messages is not None:
            return _admin_reply(channel, user_id, session_id, tenant, admin_messages, start_time)
    if has_file and not message:
        messages = RENDERERS[channel](build_turn({"bot_message": channel_admin.NOT_ADMIN_FILE},
                                                 max_products=0), user_id)
        return _admin_reply(channel, user_id, session_id, tenant, messages, start_time)

    if not message:
        return _error(400, "EMPTY_MESSAGE", "message or a known reply_id is required.")

    # Emoji-only and similar: nothing to answer. Tapped replies always pass.
    if (settings.get("text_only") and not body.get("reply_id")
            and not any(ch.isalnum() for ch in message)):
        return _skipped(channel, user_id, account_id, "no_text")

    # ── "unlink" / "log out": handled here, never sent to the chat engine ──
    if message.strip().lower() in channel_link.UNLINK_COMMANDS:
        was_linked = channel_link.unlink(channel, user_id, tenant=tenant)
        conv = db.session.get(Conversation, session_id)
        if conv is not None and was_linked:
            # Clear the account state the signed-in turns built up.
            conv.customer_id = None
            conv.context_data = {}
            conv.flow_state = "idle"
            db.session.commit()
        _bind_resident_loader(tenant)
        text = reply_text("signin.signed_out_channel") if was_linked else reply_text("signin.not_signed_in_channel")
        messages = RENDERERS[channel](build_turn({"bot_message": text}, max_products=0), user_id)
        logger.info(f"POST /chat/channel | unlink | tenant={tenant.tenant_id} | {channel} | linked={was_linked}")
        return jsonify({"success": True, "channel": channel, "user_id": user_id,
                        "session_id": str(session_id), "intent": "unlink", "messages": messages}), 200

    # Who is writing: the verified link for this channel user, or a guest.
    link = channel_link.find_link(channel, user_id)

    # ── Build the widget-equivalent request ──
    conversation = db.session.get(Conversation, session_id)
    raw_ctx = body.get("user_context") if isinstance(body.get("user_context"), dict) else {}
    user_context = {k: raw_ctx[k] for k in _ALLOWED_CONTEXT_KEYS if raw_ctx.get(k)}
    # The widget echoes flow_state; /chat and the usage guard both read it.
    user_context["flow_state"] = (conversation.flow_state if conversation else None) or "idle"

    chat_body = {"message": message, "page": page, "user_context": user_context}

    miraq_trace.received(channel, user_id, session_id,
                         tenant.site_domain or tenant.shopify_domain, message, link is not None)

    link_token = link.link_token if link is not None else ""
    status, data = _dispatch_chat(chat_body, session_id, tenant.license_id,
                                  channel, user_id, link.customer_id if link else "", link_token)

    # WooCommerce: the plugin refused this chat's token, so the link is over.
    if link_token and woo_client.pop_refused_token(link_token):
        channel_link.unlink(channel, user_id)
        conv = db.session.get(Conversation, session_id)
        if conv is not None:
            conv.customer_id = None
            conv.context_data = {}
            conv.flow_state = "idle"
            db.session.commit()
        link = None
        logger.info(f"POST /chat/channel | store refused the chat sign-in, link removed | "
                    f"tenant={tenant.tenant_id} | {channel}")
        data = {"success": True, "bot_message": reply_text("signin.ended_channel"), "intent": data.get("intent", "")}

    if channel in _IN_CHAT_HANDOFF_CHANNELS and status < 400 and _is_handoff_request(data):
        data = _in_chat_handoff(data, channel, connection, tenant)

    # First message after signing in: confirm who they're signed in as, once.
    if link is not None and link.notice_pending and status < 400:
        notice = reply_text("signin.signed_in_channel", email=link.email_display or 'your account')
        data["bot_message"] = f"{notice}\n\n{data.get('bot_message') or ''}".strip()
        link.notice_pending = False
        db.session.commit()

    # ── Non-turn failures from /chat ──
    if status == 429:
        data = {"bot_message": reply_text("limits.daily_limit_channel"), "intent": "daily_limit_reached"}
    elif not data.get("bot_message") and status >= 400:
        data = {"bot_message": reply_text("general.error_channel"), "intent": "error"}

    _bind_resident_loader(tenant)
    store_url = _store_url(tenant)
    platform = tenant.ecommerce_backend or "shopify"
    cart = _sync_cart(session_id, data.get("actions"), platform) if store_url and status < 400 else None
    # Instagram, Shopify: each listed order also gets a View order card that
    # opens it in the customer's Shopify account.
    order_url_base = ""
    if (channel == "instagram" and data.get("orders")
            and (tenant.ecommerce_backend or "") == "shopify"):
        order_url_base = channel_link.account_orders_base(tenant.shopify_domain)
    turn = build_turn(data, max_products=CHANNEL_MAX_PRODUCT_CARDS,
                      store_url=store_url, cart=cart, session_id=str(session_id),
                      order_url_base=order_url_base, platform=platform)
    messages = RENDERERS[channel](turn, user_id)

    elapsed = round((time.time() - start_time) * 1000)
    miraq_trace.replied(channel, session_id, status, data.get("intent"), messages, turn,
                        data.get("bot_message"), elapsed)
    logger.info(
        f"POST /chat/channel | tenant={tenant.tenant_id} | {channel}:{account_id} | "
        f"session={session_id} | status={status} | intent={data.get('intent')} | "
        f"messages={len(messages)} | {elapsed}ms"
    )

    return jsonify({
        "success":    bool(data.get("success", status < 400)),
        "channel":    channel,
        "user_id":    user_id,
        "session_id": str(session_id),
        "intent":     data.get("intent", ""),
        "messages":   messages,
    }), status


# ── /channel-connections ─────────────────────────────────────────────────────

def _tenant_by_license(license_id: str):
    license_id = (license_id or "").strip()
    return Tenant.query.filter_by(license_id=license_id).first() if license_id else None


@channel_bp.route("/channel-connections", methods=["GET"])
def list_connections():
    if not _authorized():
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")

    tenant = _tenant_by_license(request.args.get("license_id"))
    if tenant is None:
        return _error(404, "UNKNOWN_TENANT", "No store with that license_id.")

    rows = (ChannelConnection.query
            .filter_by(tenant_id=tenant.tenant_id)
            .order_by(ChannelConnection.channel, ChannelConnection.created_at)
            .all())
    return jsonify({"success": True, "connections": [r.to_dict() for r in rows]})


@channel_bp.route("/channel-connections", methods=["POST"])
def upsert_connection():
    """
    Link an account to a store, or update its status / display_name.
    An account already linked to a DIFFERENT store is refused (409): moving it
    must be a deliberate DELETE then POST, never a silent reassignment.
    """
    if not _authorized():
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")

    body = request.get_json(silent=True) or {}
    channel = _norm_channel(body.get("channel"))
    account_id = str(body.get("external_account_id") or "").strip()
    status = str(body.get("status") or "active").strip().lower()

    if channel not in SUPPORTED_CHANNELS:
        return _error(400, "INVALID_CHANNEL", f"channel must be one of: {', '.join(sorted(SUPPORTED_CHANNELS))}")
    if not account_id:
        return _error(400, "MISSING_EXTERNAL_ACCOUNT_ID", "external_account_id is required.")
    if status not in ("active", "disabled"):
        return _error(400, "INVALID_STATUS", "status must be 'active' or 'disabled'.")

    tenant = _tenant_by_license(body.get("license_id"))
    if tenant is None:
        return _error(404, "UNKNOWN_TENANT", "No store with that license_id.")

    row = ChannelConnection.query.filter_by(channel=channel, external_account_id=account_id).first()
    if row is not None and row.tenant_id != tenant.tenant_id:
        return _error(409, "ACCOUNT_LINKED_ELSEWHERE",
                      "This account is connected to another store. Delete that connection first.")

    created = row is None
    if created:
        row = ChannelConnection(tenant_id=tenant.tenant_id, channel=channel, external_account_id=account_id)
        db.session.add(row)
    row.status = status
    if "display_name" in body:
        row.display_name = (str(body.get("display_name") or "").strip() or None)
    db.session.commit()

    logger.info(
        f"channel-connections: {'created' if created else 'updated'} | "
        f"tenant={tenant.tenant_id} | {channel}:{account_id} | status={status}"
    )
    return jsonify({"success": True, "created": created, "connection": row.to_dict()}), (201 if created else 200)


@channel_bp.route("/channel-connections", methods=["DELETE"])
def delete_connection():
    if not _authorized():
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")

    body = request.get_json(silent=True) or {}
    channel = _norm_channel(body.get("channel"))
    account_id = str(body.get("external_account_id") or "").strip()

    row = ChannelConnection.query.filter_by(channel=channel, external_account_id=account_id).first()
    if row is None:
        return _error(404, "UNKNOWN_CHANNEL_ACCOUNT", "No such connection.")

    tenant_id = row.tenant_id
    from routes.instagram_connect import remove_connections
    remove_connections([row])   # unsubscribes an Instagram Page first
    db.session.commit()
    logger.info(f"channel-connections: deleted | tenant={tenant_id} | {channel}:{account_id}")
    return jsonify({"success": True})


# ── Page tokens for the webhook service ──────────────────────────────────────
# The webhook service sends each reply with the token of the account that was
# messaged, fetched here (it may cache it in memory for a few minutes, never
# on disk or in logs). Responses are never logged and never cached.

def _token_row():
    channel = _norm_channel(request.values.get("channel"))
    account_id = str(request.values.get("external_account_id") or "").strip()
    if channel not in ("instagram", "whatsapp"):
        return None, _error(400, "INVALID_CHANNEL", "Tokens are kept for instagram and whatsapp only.")
    if not account_id:
        return None, _error(400, "MISSING_ACCOUNT_ID", "external_account_id is required.")
    row = ChannelConnection.query.filter_by(channel=channel, external_account_id=account_id).first()
    if row is None:
        return None, _error(404, "UNKNOWN_CHANNEL_ACCOUNT", "This account is not connected to any store.")
    return row, None


@channel_bp.route("/channel-connections/token", methods=["GET"])
def connection_token():
    """
    The token to reply from this account with.
      200 {login_type, page_id, access_token, display_name}
          login_type "instagram": an Instagram Login token; send through
          graph.instagram.com; page_id is null.
          login_type "facebook": a Page token; send through graph.facebook.com.
      200 (channel=whatsapp) {login_type: "embedded_signup", phone_number_id,
          business_account_id, access_token, display_name}: the number's
          business token; send through graph.facebook.com/<phone_number_id>/messages.
          A number linked by hand has no token (409 NO_TOKEN): keep using the
          service's own token for it.
      404 UNKNOWN_CHANNEL_ACCOUNT   not connected to any store
      403 STORE_INACTIVE            store uninstalled / inactive, or connection disabled
      409 TOKEN_INVALID             Meta rejected the token, or it expired; the merchant must reconnect
      409 NO_TOKEN                  connected without a token (e.g. added by hand)
    """
    if not _authorized():
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")
    row, error = _token_row()
    if error:
        return error
    tenant = db.session.get(Tenant, row.tenant_id)
    if tenant is None or tenant.status not in _SERVABLE_STATUSES or not row.is_active:
        return _error(403, "STORE_INACTIVE", "The store for this account is not active.")
    if row.token_status == "invalid" or row.token_expired:
        return _error(409, "TOKEN_INVALID", "Meta rejected this account's token, or it expired; the store must reconnect.")
    token = row.access_token
    if row.channel == "whatsapp":
        if not token or not row.is_embedded_signup:
            return _error(409, "NO_TOKEN", "No token is saved for this number (linked by hand).")
        resp = jsonify({"success": True, "channel": row.channel,
                        "external_account_id": row.external_account_id,
                        "login_type": row.login_type, "phone_number_id": row.external_account_id,
                        "business_account_id": row.business_account_id,
                        "access_token": token, "display_name": row.display_name})
        resp.headers["Cache-Control"] = "no-store"
        return resp, 200
    # Facebook Login rows send through their Page; Instagram Login rows have none.
    if not token or not (row.page_id or row.is_instagram_login):
        return _error(409, "NO_TOKEN", "No token is saved for this account; the store must reconnect.")
    resp = jsonify({"success": True, "channel": row.channel,
                    "external_account_id": row.external_account_id,
                    "login_type": row.login_type or "facebook",
                    "page_id": row.page_id, "access_token": token,
                    "display_name": row.display_name})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@channel_bp.route("/channel-connections/token-invalid", methods=["POST"])
def connection_token_invalid():
    """
    The webhook service reports that Meta rejected the token (error 190,
    after refetching it once). Marks it invalid; the admin then asks the
    merchant to reconnect. Other Meta errors are not reported here.
    """
    if not _authorized():
        return _error(401, "UNAUTHORIZED", "Missing or invalid X-MiraQ-Channel-Key.")
    body = request.get_json(silent=True) or {}
    if body.get("error_code") != 190:
        return _error(400, "NOT_A_TOKEN_ERROR", "Only Meta error 190 marks a token invalid.")
    row = ChannelConnection.query.filter_by(
        channel=_norm_channel(body.get("channel")),
        external_account_id=str(body.get("external_account_id") or "").strip(),
    ).first()
    if row is None or not (row.channel == "instagram" or row.is_embedded_signup):
        return _error(404, "UNKNOWN_CHANNEL_ACCOUNT", "This account is not connected to any store.")
    row.token_status = "invalid"
    db.session.commit()
    logger.warning(
        f"channel-connections: token marked invalid | tenant={row.tenant_id} | "
        f"{row.channel}:{row.external_account_id} | subcode={body.get('error_subcode')}"
    )
    return jsonify({"success": True})