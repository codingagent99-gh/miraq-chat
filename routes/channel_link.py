"""
routes/channel_link.py — the web pages of the channel sign-in
(see channel_link.py for the whole flow).

  GET /channel-link/start?s=<state>
      "You're linking this chat to <store>" + Continue → the store's sign-in
      (Shopify's customer login, or the WooCommerce site's plugin page).
  GET /channel-link/shopify/callback?code&state   (or ?error=…&state)
      Shopify: finishes the sign-in, saves the link, says "go back to the chat".
  GET /channel-link/done?s=<state>
      WooCommerce: where the plugin sends the shopper after it linked the chat
      (POST /webhooks/woocommerce/<licence>/channel-link, routes/webhook_routes.py).
      Says "go back to the chat"; shows only within DONE_PAGE_MINUTES.

All are exempt from licence-based tenant lookup (store_registry): the store
comes from the state value, and the state is what authenticates the request.

Every page is sent with Referrer-Policy: no-referrer, because the state is in
the URL and must not leak to the store's page in a Referer header, and with
X-Frame-Options: DENY and no-store caching.
"""

import html
import os
import re

from flask import Blueprint, request

import channel_link as cl
from chat_logger import get_logger
from store_registry import bind_tenant_db

logger = get_logger("miraq_chat")

channel_link_bp = Blueprint("channel_link", __name__)


# ── Page look ────────────────────────────────────────────────────────────────
# One centred card on a light page, MiraQ blue for the brand line and button,
# a dark version when the phone is in dark mode (Instagram's browser often is).
# Everything is inline: no fonts, images or scripts are loaded from anywhere.

_BRAND_BLUE = "#1565C0"

_PAGE_CSS = (
    ":root{--brand:#1565C0;--brand-hover:#0D47A1;--brand-text:#1565C0;--page:#f4f6fa;"
    "--card:#ffffff;--line:#e3e7ef;--text:#1a1d24;--muted:#5d6475;"
    "--i-link-bg:#e8f0fb;--i-link:#1565C0;--i-ok-bg:#e7f6ec;--i-ok:#1e7e34;"
    "--i-neutral-bg:#eef0f4;--i-neutral:#5d6475;--i-error-bg:#fdecec;--i-error:#c62828;"
    "--shadow:0 1px 2px rgba(16,24,40,.04),0 8px 24px rgba(16,24,40,.06)}"
    "@media (prefers-color-scheme:dark){:root{--brand:#1976D2;--brand-hover:#1E88E5;"
    "--brand-text:#7ab4f5;--page:#0f1115;--card:#181b22;--line:#2a2f3a;--text:#eceef3;"
    "--muted:#a0a7b7;--i-link-bg:rgba(122,180,245,.14);--i-link:#7ab4f5;"
    "--i-ok-bg:rgba(102,187,106,.16);--i-ok:#81c784;--i-neutral-bg:rgba(160,167,183,.14);"
    "--i-neutral:#a0a7b7;--i-error-bg:rgba(239,83,80,.16);--i-error:#ef9a9a;--shadow:none}}"
    "*{box-sizing:border-box}"
    "body{margin:0;background:var(--page);color:var(--muted);line-height:1.6;"
    "font-family:system-ui,-apple-system,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;"
    "-webkit-text-size-adjust:100%}"
    ".wrap{min-height:100vh;display:flex;justify-content:center;align-items:flex-start;"
    "padding:56px 16px}"
    ".card{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);"
    "border-radius:16px;padding:28px 26px;box-shadow:var(--shadow)}"
    ".brand{display:flex;align-items:center;gap:8px;margin:0 0 22px;font-size:.85rem;"
    "font-weight:600;color:var(--brand-text);letter-spacing:.01em}"
    ".brand svg{width:18px;height:18px}"
    ".icon{width:48px;height:48px;border-radius:50%;display:flex;align-items:center;"
    "justify-content:center;margin:0 0 16px}"
    ".icon svg{width:24px;height:24px}"
    ".icon-link{background:var(--i-link-bg);color:var(--i-link)}"
    ".icon-success{background:var(--i-ok-bg);color:var(--i-ok)}"
    ".icon-neutral{background:var(--i-neutral-bg);color:var(--i-neutral)}"
    ".icon-error{background:var(--i-error-bg);color:var(--i-error)}"
    "h1{margin:0 0 12px;font-size:1.35rem;line-height:1.3;font-weight:700;color:var(--text)}"
    "p{margin:0 0 12px;font-size:.97rem}"
    "strong{color:var(--text);font-weight:600;overflow-wrap:anywhere}"
    ".btn{display:block;margin-top:20px;padding:14px 18px;border-radius:12px;"
    "background:var(--brand);color:#fff;text-align:center;text-decoration:none;"
    "font-weight:600;font-size:1rem;line-height:1.3}"
    ".btn:hover{background:var(--brand-hover)}"
    ".btn:focus-visible{outline:3px solid var(--brand-text);outline-offset:3px}"
    ".muted{margin:22px 0 0;padding-top:16px;border-top:1px solid var(--line);"
    "font-size:.85rem;color:var(--muted)}"
    "@media (max-width:480px){.wrap{padding:20px 12px}.card{padding:24px 20px}}"
)

_SVG_OPEN = ("<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' "
             "stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>")

# Simple line icons, drawn here; keyed by the icon= argument of _page().
_ICONS = {
    "link": ("<path d='M10 14a4 4 0 0 0 5.66 0l3-3a4 4 0 0 0-5.66-5.66l-1 1'/>"
             "<path d='M14 10a4 4 0 0 0-5.66 0l-3 3a4 4 0 0 0 5.66 5.66l1-1'/>"),
    "success": "<path d='M5 12.5l4.5 4.5L19 7.5'/>",
    "neutral": "<path d='M7 12h10'/>",
    "error": "<path d='M12 7v6'/><path d='M12 17h.01'/>",
}

_BRAND_MARK = "<path d='M4 5h16v11H9l-5 4z'/><path d='M8 10h8'/>"


def _page(title: str, body_html: str, status: int = 200, icon: str = ""):
    """
    A sign-in page: the MiraQ Shopper line, an optional status icon ("link",
    "success", "neutral", "error") and body_html, in one centred card.
    """
    icon_html = (f"<div class='icon icon-{icon}'>{_SVG_OPEN}{_ICONS[icon]}</svg></div>"
                 if icon in _ICONS else "")
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<meta name='theme-color' content='{_BRAND_BLUE}'>"
        f"<title>{html.escape(title)}</title>"
        f"<style>{_PAGE_CSS}</style>"
        "</head><body><div class='wrap'><main class='card'>"
        f"<div class='brand'>{_SVG_OPEN}{_BRAND_MARK}</svg>MiraQ Shopper</div>"
        f"{icon_html}{body_html}"
        "</main></div></body></html>"
    )
    return doc, status, {
        "Content-Type": "text/html; charset=utf-8",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
    }


def _error_page(message: str, status: int = 400):
    return _page("Sign-in", f"<h1>Sign-in didn't work</h1><p>{html.escape(message)}</p>"
                            "<p class='muted'>Go back to the chat and ask again to get a new link.</p>",
                 status, icon="error")


def _store_label(tenant) -> str:
    if (tenant.ecommerce_backend or "") != "shopify":
        from urllib.parse import urlparse
        domain = (tenant.site_domain or urlparse(tenant.wp_base_url or "").hostname or "").strip()
        return domain[4:] if domain.startswith("www.") else domain or "this store"
    domain = (tenant.shopify_domain or "").strip()
    return domain[: -len(".myshopify.com")] if domain.endswith(".myshopify.com") else domain or "this store"


# ── Instagram: after a successful sign-in ────────────────────────────────────
# The shopper gets a message in the Instagram chat straight away, and the
# signed-in page closes itself where the browser allows it (not in Instagram's
# in-app browser, where the shopper closes it with the ✕).

_IG_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_IG_INBOX_URL = "https://www.instagram.com/direct/inbox/"


def _instagram_connection(tenant):
    """This store's active Instagram connection, or None (one account per store)."""
    from models.channel_connection import ChannelConnection
    return (ChannelConnection.query
            .filter_by(tenant_id=tenant.tenant_id, channel="instagram", status="active")
            .first())


def _instagram_chat_url(connection) -> str:
    """ig.me link to the store's DM thread; the inbox when no @username is stored."""
    name = str(getattr(connection, "display_name", "") or "").strip()
    if name.startswith("@") and _IG_USERNAME_RE.match(name[1:]):
        return f"https://ig.me/m/{name[1:]}"
    return _IG_INBOX_URL


def _start_page_store_name(tenant, channel: str) -> str:
    """
    The store's name as a shopper knows it. Instagram: the Facebook Page name
    saved at connect, else the @handle they're chatting with, else the
    store's label (myshopify name or site domain). Other channels: the label.
    """
    if channel == "instagram":
        try:
            connection = _instagram_connection(tenant)
        except Exception as e:
            logger.error(f"channel_link: store name lookup failed | tenant={tenant.tenant_id} | {e}")
            connection = None
        if connection is not None:
            page_name = str(connection.page_name or "").strip()
            if page_name:
                return page_name
            # display_name is "@username", or the bare numeric account id when
            # Meta gave no username; only the handle means anything to a shopper.
            handle = str(connection.display_name or "").strip()
            if handle.startswith("@") and len(handle) > 1:
                return handle
    return _store_label(tenant)


# Next steps offered with the signed-in message; the webhook service numbers them.
SIGNED_IN_OPTIONS = ("Show me my recent orders", "Reorder my last order", "Track my order")
REORDER_OPTION = "Reorder my last order"


def _signed_in_options(tenant) -> list:
    """SIGNED_IN_OPTIONS, without reorder for a WooCommerce store whose plugin
    can't build a cart from a link (before 1.0.18)."""
    from channels.cart import woo_cart_base
    if (tenant.ecommerce_backend or "") == "woocommerce" and not woo_cart_base(tenant):
        return [o for o in SIGNED_IN_OPTIONS if o != REORDER_OPTION]
    return list(SIGNED_IN_OPTIONS)


def _channel_name(channel: str) -> str:
    """The channel as people write it: "WhatsApp", "Instagram"."""
    return {"whatsapp": "WhatsApp", "instagram": "Instagram"}.get(channel, channel.capitalize())


def _signed_in_text(link) -> str:
    return (f"✅ You're signed in as {link.email_display or 'your account'}. "
            "Not you? Reply Sign out.")


def _send_whatsapp_signed_in_message(tenant, link, channel_user_id: str, options) -> bool:
    """
    WhatsApp: the same "You're signed in" message, with the options drawn by
    the WhatsApp renderer (buttons, or a list when a title is too long). Sent
    through the WhatsApp webhook service (whatsapp_push.py). True if sent; then
    the one-time "Signed in as" notice is marked as shown.
    """
    import whatsapp_push
    from channels import RENDERERS
    from channels.common import build_turn
    from models import db

    turn = build_turn({"bot_message": _signed_in_text(link), "suggestions": list(options)},
                      max_products=0)
    if not whatsapp_push.send(tenant, channel_user_id, RENDERERS["whatsapp"](turn, channel_user_id)):
        return False
    link.notice_pending = False
    db.session.commit()
    return True


def _send_signed_in_message(connection, link, channel_user_id: str, options=SIGNED_IN_OPTIONS) -> bool:
    """
    Tell the shopper in the Instagram chat that they're signed in, with the
    numbered next-step options. Sent through the Instagram webhook service
    (POST <INSTAGRAM_WEBHOOK_URL>/internal/send-message), so the options are
    numbered and remembered there like every other reply (replying "2" works)
    and the message shows in its /admin log. True if it was sent; then the
    one-time "Signed in as" notice is marked as shown. Any failure is logged and
    returns False — the sign-in itself still stands, and the notice goes out on
    their next message as before.
    """
    if connection is None or connection.token_status == "invalid":
        logger.info("channel_link: signed-in message not sent | no usable Instagram connection")
        return False
    if not connection.external_account_id:
        logger.info("channel_link: signed-in message not sent | no Instagram account ID saved")
        return False
    webhook_url = os.getenv("INSTAGRAM_WEBHOOK_URL", "").strip().rstrip("/")
    if not webhook_url:
        logger.info("channel_link: signed-in message not sent | INSTAGRAM_WEBHOOK_URL not set")
        return False

    import requests
    from app_config import CHANNEL_API_KEY
    from models import db

    text = _signed_in_text(link)
    try:
        resp = requests.post(
            f"{webhook_url}/internal/send-message",
            json={
                "channel_account_id": str(connection.external_account_id),
                "recipient_id": str(channel_user_id),
                "message": {"text": text, "quick_replies": list(options)},
            },
            headers={"X-MiraQ-Channel-Key": CHANNEL_API_KEY},
            # The webhook service looks up the Page token (up to ~15 s) before
            # sending; a shorter wait could report a sent message as failed.
            timeout=20,
        )
        sent = resp.status_code == 200 and bool((resp.json() or {}).get("sent"))
        if not sent:
            logger.warning(f"channel_link: signed-in message not sent by webhook service | "
                           f"tenant={connection.tenant_id} | status={resp.status_code}")
            return False
        link.notice_pending = False
        db.session.commit()
    except Exception as e:
        logger.error(f"channel_link: signed-in message failed | tenant={connection.tenant_id} | {e}")
        return False
    logger.info(f"channel_link: signed-in message sent | tenant={connection.tenant_id}")
    return True


_INSTAGRAM_APP_UA_RE = re.compile(r"\bInstagram\b")


def _in_instagram_app() -> bool:
    """True when the page is open in Instagram's in-app browser (iPhone or Android),
    whose user agent carries an "Instagram <version>" token."""
    return bool(_INSTAGRAM_APP_UA_RE.search(request.headers.get("User-Agent", "")))


def _close_script() -> str:
    """
    Close the page where the browser allows it (a desktop browser tab can be).
    Instagram's in-app browser ignores this, so there the page stays and the
    shopper closes it with the browser's own ✕; nothing redirects anywhere.
    """
    return "<script>try{window.close();}catch(e){}</script>"


def _load(state: str):
    """(tenant, None) for a store that offers sign-in, with its database bound,
    else (None, error page)."""
    tenant = cl.tenant_from_state(state)
    if tenant is None or not tenant.is_active or not cl.sign_in_available(tenant):
        return None, _error_page("This sign-in link isn't valid.", 404)
    bind_tenant_db(tenant)
    cl.ensure_tables(tenant)
    return tenant, None


@channel_link_bp.route(cl.START_PATH, methods=["GET"])
def channel_link_start():
    state = (request.args.get("s") or "").strip()
    tenant, err = _load(state)
    if err:
        return err
    row = cl.pending_request(state)
    if row is None:
        return _error_page("This sign-in link has expired or was already used.", 410)
    try:
        if (tenant.ecommerce_backend or "") == "shopify":
            url = cl.authorize_url(tenant, state, row)
        else:
            url = cl.store_sign_in_url(tenant, state, row.channel)
    except cl.ChannelLinkError as e:
        logger.error(f"channel_link: start failed | tenant={tenant.tenant_id} | {e}")
        return _error_page(e.user_message, 502)

    channel = html.escape(_channel_name(row.channel))
    store = html.escape(_start_page_store_name(tenant, row.channel))
    return _page("Sign in", (
        f"<h1>Link your {channel} chat to use MiraQ Shopper</h1>"
        f"<p>You're linking this {channel} chat to MiraQ Shopper by <strong>{store}</strong>.</p>"
        "<p>Next you'll sign in to this store.</p>"
        f"<p><a class='btn' href='{html.escape(url)}'>Continue to sign in</a></p>"
        "<p class='muted'>Didn't ask for this, or this isn't your chat? Just close this page.</p>"
    ), icon="link")


@channel_link_bp.route(cl.CALLBACK_PATH, methods=["GET"])
def channel_link_callback():
    state = (request.args.get("state") or "").strip()
    tenant, err = _load(state)
    if err:
        return err

    # Consume first: a replayed or doubled callback finds nothing to use.
    row = cl.consume_request(state)
    if row is None:
        return _error_page("This sign-in link has expired or was already used.", 410)

    if request.args.get("error"):
        logger.info(f"channel_link: sign-in cancelled | tenant={tenant.tenant_id} | "
                    f"error={request.args.get('error')!r}")
        return _page("Sign-in cancelled", "<h1>Sign-in cancelled</h1>"
                     "<p>No problem. You can go back to the chat and ask again any time.</p>",
                     icon="neutral")

    code = (request.args.get("code") or "").strip()
    if not code:
        return _error_page("The store didn't send a sign-in code.")

    try:
        customer_id, email = cl.complete_sign_in(tenant, row, code)
    except cl.ChannelLinkError as e:
        logger.error(f"channel_link: callback failed | tenant={tenant.tenant_id} | {e}")
        return _error_page(e.user_message, 502)

    link = cl.save_link(row.channel, row.channel_user_id, customer_id, email)
    sent = notify_signed_in(tenant, row, link)
    return _signed_in_page(tenant, row, link, sent)


def notify_signed_in(tenant, row, link) -> bool:
    """Instagram, WhatsApp: send the "You're signed in" message in the chat. True if sent."""
    if row.channel == "whatsapp":
        return _send_whatsapp_signed_in_message(tenant, link, row.channel_user_id,
                                                _signed_in_options(tenant))
    if row.channel != "instagram":
        return False
    return _send_signed_in_message(_instagram_connection(tenant), link, row.channel_user_id,
                                   _signed_in_options(tenant))


@channel_link_bp.route(cl.DONE_PATH, methods=["GET"])
def channel_link_done():
    """WooCommerce: the plugin linked the chat and sent the shopper here."""
    state = (request.args.get("s") or "").strip()
    tenant, err = _load(state)
    if err:
        return err
    row = cl.used_request(state)
    link = cl.find_link(row.channel, row.channel_user_id) if row is not None else None
    if row is None or link is None:
        return _error_page("This sign-in link has expired or was already used.", 410)
    # The completion call sent the chat message; it clears notice_pending.
    sent = row.channel in ("instagram", "whatsapp") and not link.notice_pending
    return _signed_in_page(tenant, row, link, sent)


def _signed_in_page(tenant, row, link, sent: bool):
    """The "You're signed in" page, for both stores' sign-ins."""
    channel = html.escape(_channel_name(row.channel))
    linked_to = (f"<p>Your {channel} chat is now linked to "
                 f"<strong>{html.escape(link.email_display or 'your account')}</strong>.</p>")
    sign_out_hint = "<p class='muted'>To sign out of the chat later, reply “Sign out”.</p>"
    resend_hint = f"<p>Go back to {channel} and send your question again, for example “show my orders”.</p>"

    if row.channel == "whatsapp":
        import whatsapp_push
        chat_url = whatsapp_push.chat_url(whatsapp_push.connection(tenant))
        next_step = ("<p>We've sent you a message on WhatsApp. You can close this page "
                     "and carry on in the chat.</p>"
                     if sent else resend_hint)
        back = (f"<p><a class='btn' href='{html.escape(chat_url)}'>Back to WhatsApp chat</a></p>"
                if chat_url else "")
        return _page("Signed in", (
            "<h1>You're signed in</h1>" + linked_to + next_step + back + sign_out_hint
            + _close_script()
        ), icon="success")

    if row.channel != "instagram":
        return _page("Signed in", "<h1>You're signed in</h1>" + linked_to + resend_hint + sign_out_hint,
                     icon="success")

    connection = _instagram_connection(tenant)

    # Inside the Instagram app the page can't close itself, and an ig.me link
    # only loads Instagram's website in the same in-app browser — so there the
    # shopper is told to tap ✕, and no Back button is shown.
    if _in_instagram_app():
        next_step = ("<p>We've sent you a message on Instagram. "
                     "Tap ✕ at the top to go back to the chat.</p>"
                     if sent else
                     "<p>Tap ✕ at the top to go back to Instagram, then send your question "
                     "again, for example “show my orders”.</p>")
        return _page("Signed in", "<h1>You're signed in</h1>" + linked_to + next_step + sign_out_hint,
                     icon="success")

    chat_url = _instagram_chat_url(connection)
    next_step = ("<p>We've sent you a message on Instagram. You can close this page "
                 "and carry on in the chat.</p>"
                 if sent else resend_hint)
    return _page("Signed in", (
        "<h1>You're signed in</h1>" + linked_to + next_step
        + f"<p><a class='btn' href='{html.escape(chat_url)}'>Back to Instagram chat</a></p>"
        + sign_out_hint
        + _close_script()
    ), icon="success")