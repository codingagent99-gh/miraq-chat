"""
routes/channel_link.py — the two web pages of the channel sign-in
(see channel_link.py for the whole flow).

  GET /channel-link/start?s=<state>
      "You're linking this chat to <store>" + Continue → Shopify sign-in.
  GET /channel-link/shopify/callback?code&state   (or ?error=…&state)
      Finishes the sign-in, saves the link, says "go back to the chat".

Both are exempt from licence-based tenant lookup (store_registry): the store
comes from the state value, and the state is what authenticates the request.

Every page is sent with Referrer-Policy: no-referrer, because the state is in
the URL and must not leak to Shopify's page in a Referer header, and with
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


def _page(title: str, body_html: str, status: int = 200):
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:28rem;margin:3rem auto;"
        "padding:0 1.25rem;line-height:1.55;color:#1a1a1a}h1{font-size:1.4rem}"
        ".btn{display:inline-block;background:#1a1a1a;color:#fff;padding:.75rem 1.25rem;border-radius:10px;"
        "text-decoration:none;font-weight:600}.muted{color:#5d6273;font-size:.9rem}</style>"
        f"</head><body>{body_html}</body></html>"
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
                 status)


def _store_label(tenant) -> str:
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
    myshopify label. Other channels: the myshopify label, as before.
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


def _send_signed_in_message(connection, link, channel_user_id: str) -> bool:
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

    text = (f"✅ You're signed in as {link.email_display or 'your account'}. "
            "Not you? Reply Sign out.")
    try:
        resp = requests.post(
            f"{webhook_url}/internal/send-message",
            json={
                "channel_account_id": str(connection.external_account_id),
                "recipient_id": str(channel_user_id),
                "message": {"text": text, "quick_replies": list(SIGNED_IN_OPTIONS)},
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
    """(tenant, None) for a Shopify store whose database is bound, else (None, error page)."""
    tenant = cl.tenant_from_state(state)
    if tenant is None or (tenant.ecommerce_backend or "") != "shopify" or not tenant.is_active:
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
        url = cl.authorize_url(tenant, state, row)
    except cl.ChannelLinkError as e:
        logger.error(f"channel_link: start failed | tenant={tenant.tenant_id} | {e}")
        return _error_page(e.user_message, 502)

    channel = html.escape(row.channel.capitalize())
    store = html.escape(_start_page_store_name(tenant, row.channel))
    return _page("Sign in", (
        f"<h1>Link your {channel} chat</h1>"
        f"<p>You're linking this {channel} chat to your account at <strong>{store}</strong>, "
        "so the assistant can show your orders.</p>"
        "<p>Next you'll sign in with the store's own login. We never see your password.</p>"
        f"<p><a class='btn' href='{html.escape(url)}'>Continue to sign in</a></p>"
        "<p class='muted'>Didn't ask for this, or this isn't your chat? Just close this page.</p>"
    ))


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
                     "<p>No problem. You can go back to the chat and ask again any time.</p>")

    code = (request.args.get("code") or "").strip()
    if not code:
        return _error_page("The store didn't send a sign-in code.")

    try:
        customer_id, email = cl.complete_sign_in(tenant, row, code)
    except cl.ChannelLinkError as e:
        logger.error(f"channel_link: callback failed | tenant={tenant.tenant_id} | {e}")
        return _error_page(e.user_message, 502)

    link = cl.save_link(row.channel, row.channel_user_id, customer_id, email)
    channel = html.escape(row.channel.capitalize())
    linked_to = (f"<p>Your {channel} chat is now linked to "
                 f"<strong>{html.escape(link.email_display or 'your account')}</strong>.</p>")
    sign_out_hint = "<p class='muted'>To sign out of the chat later, reply “Sign out”.</p>"
    resend_hint = f"<p>Go back to {channel} and send your question again, for example “show my orders”.</p>"

    if row.channel != "instagram":
        return _page("Signed in", "<h1>You're signed in</h1>" + linked_to + resend_hint + sign_out_hint)

    connection = _instagram_connection(tenant)
    sent = _send_signed_in_message(connection, link, row.channel_user_id)

    # Inside the Instagram app the page can't close itself, and an ig.me link
    # only loads Instagram's website in the same in-app browser — so there the
    # shopper is told to tap ✕, and no Back button is shown.
    if _in_instagram_app():
        next_step = ("<p>We've sent you a message on Instagram. "
                     "Tap ✕ at the top to go back to the chat.</p>"
                     if sent else
                     "<p>Tap ✕ at the top to go back to Instagram, then send your question "
                     "again, for example “show my orders”.</p>")
        return _page("Signed in", "<h1>You're signed in</h1>" + linked_to + next_step + sign_out_hint)

    chat_url = _instagram_chat_url(connection)
    next_step = ("<p>We've sent you a message on Instagram. You can close this page "
                 "and carry on in the chat.</p>"
                 if sent else resend_hint)
    return _page("Signed in", (
        "<h1>You're signed in</h1>" + linked_to + next_step
        + f"<p><a class='btn' href='{html.escape(chat_url)}'>Back to Instagram chat</a></p>"
        + sign_out_hint
        + _close_script()
    ))