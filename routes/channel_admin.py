"""
routes/channel_admin.py — the pages a store admin goes through to link a
WhatsApp number, and the export file WhatsApp fetches (channel_admin.py).

  GET  /channel-admin/start?s=<state>      what is being linked, then Continue:
                                           Shopify: staff login (per-user OAuth)
                                           WooCommerce: the plugin's wp-admin page
  (Shopify's callback is the app's own /shopify/auth/callback: routes/shopify_oauth
   passes a "cadm." state to shopify_callback() below.)
  POST /channel-admin/confirm              Shopify: the Link button (state + confirm code)
  GET  /channel-admin/file/<name>?k=<token> the reply text .xlsx for WhatsApp to send

The page look is routes/channel_link's sign-in pages.
"""
import html
import urllib.parse

import requests as http_requests
from flask import Blueprint, Response, request

import channel_admin as ca
import whatsapp_push
from channel_link import public_base_url
from chat_logger import get_logger
from routes.channel_link import _close_script, _page
from store_registry import bind_tenant_db

logger = get_logger("miraq_chat")

channel_admin_bp = Blueprint("channel_admin", __name__)


def _error_page(message: str, status: int = 400):
    return _page("Link WhatsApp", f"<h1>That didn't work</h1><p>{html.escape(message)}</p>"
                                  "<p class='muted'>Go back to WhatsApp and send <strong>admin</strong> "
                                  "to get a new link.</p>",
                 status, icon="error")


_EXPIRED = "This link has expired or was already used."


def _load(state: str):
    """(tenant, None) with its database bound, else (None, error page)."""
    tenant = ca.tenant_from_state(state)
    if tenant is None or not tenant.is_active or not ca.sign_in_available(tenant):
        return None, _error_page("This link isn't valid.", 404)
    bind_tenant_db(tenant)
    ca.ensure_tables(tenant)
    return tenant, None


def _shopify_authorize_url(tenant, state: str) -> str:
    """The store's OAuth consent in per-user mode: the answer names the staff
    member who logged in. redirect_uri is the app's install callback, which is
    already in its redirect_urls."""
    from routes.shopify_oauth import _app_url, scopes_for
    from shopify_apps import app_for_shop, callback_path
    shop = tenant.shopify_domain
    app = app_for_shop(shop)
    return f"https://{shop}/admin/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": app.client_id,
        "scope": scopes_for(app),
        "redirect_uri": _app_url(callback_path(app)),
        "state": state,
        "grant_options[]": "per-user",
    })


@channel_admin_bp.route(ca.START_PATH, methods=["GET"])
def channel_admin_start():
    state = (request.args.get("s") or "").strip()
    tenant, err = _load(state)
    if err:
        return err
    row = ca.pending_request(state)
    if row is None:
        return _error_page(_EXPIRED, 410)
    shopify = (tenant.ecommerce_backend or "") == "shopify"
    url = _shopify_authorize_url(tenant, state) if shopify else ca.store_link_url(tenant, state)
    store = html.escape(ca.store_display_name(tenant))
    number = html.escape(ca.mask_number(row.channel_user_id))
    where = "Shopify admin" if shopify else "your WordPress admin"
    return _page("Link WhatsApp", (
        "<h1>Manage MiraQ from WhatsApp</h1>"
        f"<p>This links WhatsApp <strong>{number}</strong> to <strong>{store}</strong>, "
        "so it can export and import the chat's reply text.</p>"
        f"<p>Next you'll sign in to {where}.</p>"
        f"<p><a class='btn' href='{html.escape(url)}'>Continue</a></p>"
        "<p class='muted'>Didn't ask for this, or don't know this number? Just close this page.</p>"
    ), icon="link")


def shopify_callback(shop: str, code: str, state: str, app):
    """
    The staff login came back (HMAC already checked by routes/shopify_oauth).
    Exchange the code for an online token, only to learn who logged in, and
    ask them to confirm the number.
    """
    tenant = ca.tenant_from_state(state)
    if (tenant is None or (tenant.ecommerce_backend or "") != "shopify"
            or (tenant.shopify_domain or "").lower() != shop):
        logger.warning(f"channel_admin: callback for another store | shop={shop}")
        return _error_page("This link isn't valid.", 404)
    tenant, err = _load(state)
    if err:
        return err
    if ca.pending_request(state) is None:
        return _error_page(_EXPIRED, 410)
    try:
        resp = http_requests.post(
            f"https://{shop}/admin/oauth/access_token",
            data={"client_id": app.client_id, "client_secret": app.client_secret, "code": code},
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as e:
        logger.error(f"channel_admin: token exchange failed | shop={shop} | {e}")
        return _error_page("Shopify didn't confirm the sign-in. Please try again.", 502)
    user = payload.get("associated_user") if isinstance(payload, dict) else None
    if not isinstance(user, dict) or not user.get("id"):
        logger.warning(f"channel_admin: no staff user in the answer | shop={shop}")
        return _error_page("Shopify didn't confirm a staff login. Please try again.", 403)
    name = " ".join(str(user.get(k) or "").strip() for k in ("first_name", "last_name")).strip()
    confirm = ca.verify_request(state, name or str(user.get("email") or ""))
    if confirm is None:
        return _error_page(_EXPIRED, 410)
    row = ca.pending_request(state)
    number = html.escape(ca.mask_number(row.channel_user_id))
    store = html.escape(ca.store_display_name(tenant))
    logger.info(f"channel_admin: staff login confirmed | tenant={tenant.tenant_id}")
    return _page("Link WhatsApp", (
        f"<h1>Link WhatsApp {number}?</h1>"
        f"<p>WhatsApp <strong>{number}</strong> will be able to export and import the reply text "
        f"of <strong>{store}</strong>.</p>"
        f"<form method='post' action='{html.escape(public_base_url() + ca.CONFIRM_PATH)}' "
        "style='margin:0'>"
        f"<input type='hidden' name='s' value='{html.escape(state)}'>"
        f"<input type='hidden' name='c' value='{html.escape(confirm)}'>"
        "<button class='btn' type='submit' style='width:100%;border:0;cursor:pointer'>Link</button>"
        "</form>"
        "<p class='muted'>Don't know this number? Close this page and nothing is linked.</p>"
    ), icon="link")


@channel_admin_bp.route(ca.CONFIRM_PATH, methods=["POST"])
def channel_admin_confirm():
    state = (request.form.get("s") or "").strip()
    code = (request.form.get("c") or "").strip()
    if not ca.is_admin_state(state) or not code:
        return _error_page("This link isn't valid.", 400)
    tenant, err = _load(state)
    if err:
        return err
    row = ca.consume_request(state, confirm_code=code)
    if row is None:
        return _error_page(_EXPIRED, 410)
    ca.link_admin(row.channel, row.channel_user_id, row.admin_name or "")
    sent = ca.notify_linked(tenant, row.channel_user_id)
    logger.info(f"channel_admin: linked | tenant={tenant.tenant_id} | {row.channel} | message_sent={sent}")
    return done_page(row.channel_user_id, sent, whatsapp_push.chat_url(whatsapp_push.connection(tenant)))


def done_page(channel_user_id: str, sent: bool = False, chat_url: str = ""):
    number = html.escape(ca.mask_number(channel_user_id))
    next_step = ("<p>We've sent you a message on WhatsApp. You can close this page "
                 "and carry on in the chat.</p>"
                 if sent else
                 "<p>Go back to WhatsApp and send <strong>admin</strong>.</p>")
    back = (f"<p><a class='btn' href='{html.escape(chat_url)}'>Back to WhatsApp chat</a></p>"
            if chat_url else "")
    return _page("WhatsApp linked", (
        "<h1>WhatsApp linked</h1>"
        f"<p><strong>{number}</strong> can now manage the reply text.</p>"
        + next_step + back + _close_script()
    ), icon="success")


@channel_admin_bp.route(ca.FILE_PATH + "/<name>", methods=["GET"])
def channel_admin_file(name):
    import reply_csv
    tenant = ca.tenant_from_file_token(request.args.get("k") or "")
    if tenant is None or not tenant.is_active or name != reply_csv.XLSX_FILENAME:
        return Response("Not found", status=404, mimetype="text/plain")
    data = reply_csv.build_xlsx(tenant.features)
    logger.info(f"channel_admin: export file fetched | tenant={tenant.tenant_id}")
    return Response(data, mimetype=reply_csv.XLSX_MIME, headers={
        "Content-Disposition": f'attachment; filename="{reply_csv.XLSX_FILENAME}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
