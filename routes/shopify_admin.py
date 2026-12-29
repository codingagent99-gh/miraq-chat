"""
routes/shopify_admin.py — the embedded admin page of the Shopify apps
(the public app and the custom-distribution apps share it).

The app is embedded (embedded = true) and installed through Shopify managed
installation (use_legacy_install_flow = false), so Shopify opens

    GET  /shopify/app?shop=...&host=...&embedded=1&id_token=...

inside the Shopify admin. That route serves the built React page
(built from the separate shopify-admin source into shopify-admin/dist) and nothing else. The page
then talks to the JSON routes below, every call carrying an App Bridge
session token (shopify_session.py), which is the ONLY thing that identifies
the store and the app:

    GET  /shopify/admin/status                  status of this store; also
                                                completes the install (below)
    POST /shopify/admin/retry                   re-run a failed setup
    POST /shopify/admin/instagram/start         {"connect_url"}: the login page to open
                                                in a pop-up
    POST /shopify/admin/instagram/disconnect    remove the Instagram link
    POST /shopify/admin/instagram/settings      AI replies on/off, text only
    GET  /shopify/admin/instagram/attempt       outcome of a connect started here
    POST /shopify/admin/instagram/choose        choose one of several accounts
    POST /shopify/admin/whatsapp/start          {"connect_url"}: the signup page to open
                                                in a pop-up
    POST /shopify/admin/whatsapp/settings       the "text only" switch
    POST /shopify/admin/whatsapp/disconnect     remove the WhatsApp number
    GET  /shopify/admin/overview                the Home page's numbers
                                                (admin_overview.py)
    GET  /shopify/admin/conversations           recent shopper chats (read-only)
    GET  /shopify/admin/conversations/<id>      one chat's transcript
    GET  /shopify/admin/support                 human support (WhatsApp) settings
    POST /shopify/admin/support                 save them (custom apps only for now)
    GET  /shopify/admin/replies                 the chat's standard messages, with
                                                this store's wording (reply_texts.py)
    POST /shopify/admin/replies                 save edited messages
    GET  /shopify/admin/replies/csv             the messages as a CSV file (reply_csv.py)
    POST /shopify/admin/replies/csv-check       read a filled-in CSV; saves nothing
    GET  /shopify/admin/channel-admins          WhatsApp numbers linked as store admins
    POST /shopify/admin/channel-admins/remove   unlink one, body {"id"}

CONVERSATIONS (App Store requirement 5.1.5)
-------------------------------------------
Chats shoppers have on the storefront are shown back to the merchant here.
Read-only: deletion is the privacy webhooks (shopify_compliance.py) and the
nightly purge (purge_chat_history.py, 30 days). Each store's chats live in
that store's own database, bound from the session token's shop, so a merchant
can only ever see their own store's chats. Only what MiraQ already stores is
returned: the Shopify customer id (or none for guests) and the message text.
No customer names or emails are fetched.

INSTALL WITHOUT A CALLBACK
--------------------------
Managed installation means Shopify never calls /shopify/auth/callback for
this app. The first /status after install is what creates the store: it
exchanges the session token for an expiring offline token (token exchange)
and runs the same steps as the OAuth callback — store_token, record_install,
provision_tenant (routes/shopify_oauth.py). Later loads only re-exchange when
the stored token is missing or broken, so opening the app never rebuilds the
catalog of a store that is already set up.

Two gunicorn workers and a page that may fire twice could otherwise race and
create two tenants for one shop, so the install runs under a Postgres advisory
lock per shop. A request that does not get the lock answers 202 "busy" and the
page asks again a moment later.

The custom-distribution apps use this same route (shopify_apps.is_embedded).
Their toml has the same application_url (<base>/shopify/app); the page tells
the apps apart by the `aud` of the id_token Shopify puts on the URL, and fills
in that app's client id for App Bridge.

TWO BUILDS OF THE PAGE
----------------------
The public app gets shopify-admin/dist: one page, frozen while the app is in
App Store review. The custom apps get shopify-admin-custom/dist when it is
deployed: a multi-page app (Home, Channels, Knowledge, Conversations,
Settings) whose pages are paths below the app URL, so for a custom app
/shopify/app/<page> serves the same index.html, and its assets come from
/shopify/custom-assets/. Without that build, custom apps get the public page
as before. The public page has no paths below /shopify/app (404, as before).

CONFIG (.env)
  SHOPIFY_ADMIN_DIST    built page (default: <backend>/shopify-admin/dist)
                        (the custom apps' page is always <backend>/shopify-admin-custom/dist)
  MIRAQ_SUPPORT_EMAIL   } shown on the page when set
  MIRAQ_SUPPORT_URL     }
  MIRAQ_PRIVACY_URL     }
"""

import html
import json
import os
import re
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import requests as http_requests
from flask import Blueprint, abort, jsonify, make_response, request, send_from_directory
from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import SQLAlchemyError

import admin_overview
import merchant_session
from app_config import SHOPIFY_API_VERSION
from chat_logger import get_logger
from models import db, ChannelConnection, Conversation, Message, Tenant
from models.shopify_token import ShopifyToken
from routes import instagram_connect
from routes import whatsapp_connect
from routes.shopify_oauth import (
    missing_scopes,
    provision_tenant,
    store_token,
    token_payload_error,
)
from shopify_apps import app_for_shop, public_app, record_install
from shopify_session import (
    SessionTokenError,
    TokenExchangeError,
    bearer_token,
    exchange_for_offline_token,
    staff_name,
    verify_session_token,
)

logger = get_logger("miraq_chat")

shopify_admin_bp = Blueprint("shopify_admin", __name__)

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIST = os.getenv("SHOPIFY_ADMIN_DIST", os.path.join(_BACKEND_DIR, "shopify-admin", "dist"))
_ASSETS_DIR = "app-assets"  # must match build.assetsDir in shopify-admin/vite.config.ts
ADMIN_CUSTOM_DIST = os.path.join(_BACKEND_DIR, "shopify-admin-custom", "dist")
# must match build.assetsDir in shopify-admin-custom/vite.config.ts
_CUSTOM_ASSETS_DIR = "custom-assets"

_SUPPORT = {
    "email": os.getenv("MIRAQ_SUPPORT_EMAIL", "").strip(),
    "url": os.getenv("MIRAQ_SUPPORT_URL", "").strip(),
    "privacy_url": os.getenv("MIRAQ_PRIVACY_URL", "").strip(),
}

# The storefront app embed: extensions/miraq-shopper-agent/blocks/miraq_widget.liquid
_EMBED_BLOCK_HANDLE = "miraq_widget"

_SHOP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com$")


# ── the page ─────────────────────────────────────────────────────────────────

@shopify_admin_bp.route("/shopify/app", methods=["GET"])
@shopify_admin_bp.route("/shopify/app/<path:subpath>", methods=["GET"])
def admin_page(subpath=None):
    """
    The built index.html, with the opening app's client id filled in for App
    Bridge (<meta name="shopify-api-key">) and a CSP that lets only this
    store's admin frame it — required for embedded apps.

    Custom apps get the custom build (see TWO BUILDS OF THE PAGE), including
    for paths below /shopify/app; the public app gets the public build.
    """
    app = _page_app()
    custom_index = os.path.join(ADMIN_CUSTOM_DIST, "index.html")
    use_custom = app.custom and os.path.isfile(custom_index)
    if subpath is not None and not use_custom:
        abort(404)

    index_path = custom_index if use_custom else os.path.join(ADMIN_DIST, "index.html")
    try:
        with open(index_path, encoding="utf-8") as f:
            page = f.read()
    except OSError:
        logger.error(f"shopify admin: page not built — {index_path} is missing")
        return jsonify({"error": "admin page is not deployed"}), 503

    if use_custom:
        page = _point_custom_assets(page, subpath)

    client_id = app.client_id
    if not client_id:
        logger.error("shopify admin: SHOPIFY_CLIENT_ID is not set")
        return jsonify({"error": "app not configured"}), 500
    page = page.replace("%SHOPIFY_API_KEY%", html.escape(client_id, quote=True))

    # `shop` is unsigned here, but it only widens WHO may frame the page, and
    # only to a myshopify.com host; the page itself holds nothing until a
    # session token proves the store.
    shop = (request.args.get("shop") or "").strip().lower()
    ancestors = "https://admin.shopify.com"
    if _SHOP_RE.match(shop):
        ancestors = f"https://{shop} {ancestors}"

    resp = make_response(page, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Content-Security-Policy"] = f"frame-ancestors {ancestors};"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _point_custom_assets(page: str, subpath) -> str:
    """
    The custom build links its assets as "./custom-assets/…", which only
    resolves to /shopify/custom-assets/ from /shopify/app itself. From
    /shopify/app/<a>/<b> it needs one "../" per path segment. Relative, so any
    reverse-proxy prefix in front of /shopify stays in place.
    """
    depth = subpath.count("/") + 1 if subpath else 0
    prefix = "../" * depth if depth else "./"
    return page.replace(f"./{_CUSTOM_ASSETS_DIR}/", f"{prefix}{_CUSTOM_ASSETS_DIR}/")


def _page_app():
    """
    Which app opened the page — its client id is what App Bridge needs, and
    whether it is a custom app picks the build. All apps share this URL, so it
    comes from the id_token Shopify adds when it opens the page (its `aud` is
    the app's client id; verify_session_token checks the signature with that
    app's secret). If the token is missing or stale (a reload after a minute),
    fall back to the app the store is bound to, then the public app. A wrong
    guess only makes App Bridge fail to start; nothing is served without a
    valid session token on the JSON routes.
    """
    id_token = request.args.get("id_token") or ""
    if id_token:
        try:
            _shop, app = verify_session_token(id_token)
            return app
        except SessionTokenError as e:
            logger.info(f"shopify admin: page id_token not usable, using the store's app | {e}")
    shop = (request.args.get("shop") or "").strip().lower()
    if _SHOP_RE.match(shop):
        return app_for_shop(shop)
    return public_app()


@shopify_admin_bp.route(f"/shopify/{_ASSETS_DIR}/<path:filename>", methods=["GET"])
def admin_assets(filename):
    """JS/CSS of the page. File names carry a content hash, so cache them for good."""
    directory = os.path.join(ADMIN_DIST, _ASSETS_DIR)
    if not os.path.isdir(directory):
        abort(404)
    resp = send_from_directory(directory, filename, max_age=31536000)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@shopify_admin_bp.route(f"/shopify/{_CUSTOM_ASSETS_DIR}/<path:filename>", methods=["GET"])
def admin_custom_assets(filename):
    """JS/CSS of the custom apps' page; same caching as admin_assets."""
    directory = os.path.join(ADMIN_CUSTOM_DIST, _CUSTOM_ASSETS_DIR)
    if not os.path.isdir(directory):
        abort(404)
    resp = send_from_directory(directory, filename, max_age=31536000)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


# ── auth ─────────────────────────────────────────────────────────────────────

def _session():
    """(shop, app, raw token) from the Authorization header, or (None, None, error response)."""
    try:
        token = bearer_token(request.headers.get("Authorization", ""))
        shop, app = verify_session_token(token)
    except SessionTokenError as e:
        logger.warning(f"shopify admin: rejected session token | {e} | path={request.path}")
        resp = jsonify({"error": "invalid_session"})
        # App Bridge's fetch retries once with a fresh token when it sees this.
        resp.headers["X-Shopify-Retry-Invalid-Session-Request"] = "1"
        return None, None, (resp, 401)
    return shop, app, token


@contextmanager
def _install_lock(shop: str):
    """
    Per-shop Postgres advisory lock, held on its own connection. Yields True
    if acquired. Non-blocking: a second request for the same shop gets False
    straight away instead of tying up a worker thread.
    """
    key = f"miraq-shopify-install:{shop}"
    conn = db.engine.connect()
    got = False
    try:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": key}).scalar())
        yield got
    finally:
        try:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": key})
        finally:
            conn.close()


def _busy():
    return jsonify({"state": "busy"}), 202


# ── install state ────────────────────────────────────────────────────────────

def _token_problem(shop: str):
    """Why the stored Admin API token can't be relied on, or None if it can."""
    row = db.session.get(ShopifyToken, shop)
    if row is None:
        return "no token"
    if not row.refresh_token:
        return "token has no refresh token"
    if row.last_error:
        return "last refresh failed"
    refresh_expires = row.refresh_token_expires_at
    if refresh_expires is not None:
        if refresh_expires.tzinfo is None:
            refresh_expires = refresh_expires.replace(tzinfo=timezone.utc)
        if refresh_expires <= datetime.now(timezone.utc):
            return "refresh token expired"
    if missing_scopes(row.scope or "", app_for_shop(shop)):
        return "scopes missing"
    return None


def _tenant_problem(shop: str, app):
    """Why the store needs the full install, or None if it is set up for `app`."""
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None:
        return "no tenant"
    if tenant.status == "archived":
        return "tenant archived"
    if app_for_shop(shop).client_id != app.client_id:
        return "store is bound to another app"
    return None


def _ensure_installed(shop: str, app, session_token: str):
    """
    None when the store is set up (or was just set up), else an error response.
    Must run under _install_lock.
    """
    needs_tenant = _tenant_problem(shop, app)
    needs_token = _token_problem(shop)
    if not needs_tenant and not needs_token:
        return None

    logger.info(
        f"shopify admin: token exchange | shop={shop} "
        f"tenant={needs_tenant or 'ok'} token={needs_token or 'ok'}"
    )
    try:
        payload = exchange_for_offline_token(shop, app, session_token)
    except TokenExchangeError as e:
        if e.retryable:
            resp = jsonify({"error": "invalid_session"})
            resp.headers["X-Shopify-Retry-Invalid-Session-Request"] = "1"
            return resp, 401
        return jsonify({"error": "token_exchange_failed"}), 502

    error = token_payload_error(payload, shop)
    if error:
        return error
    store_token(shop, payload)

    if needs_tenant:
        record_install(shop, app)
        error = provision_tenant(shop)
        if error:
            return error
    return None


# ── status ───────────────────────────────────────────────────────────────────

def _setup_state(tenant) -> str:
    if tenant is None:
        return "failed"
    if tenant.status == "active":
        return "ready"
    if tenant.status == "provision_failed":
        return "failed"
    return "indexing"  # warming, or anything transitional


def _instagram(shop: str, tenant):
    if (tenant is None or tenant.status == "archived" or not instagram_connect.is_configured()
            or not instagram_connect.is_offered(shop)):
        return {"available": False}
    row = (ChannelConnection.query
           .filter_by(tenant_id=tenant.tenant_id, channel="instagram")
           .order_by(ChannelConnection.updated_at.desc())
           .first())
    # The connect flow is Facebook Login, which cannot run inside the admin
    # iframe; the page opens this URL in a pop-up, adding &attempt=<id>, and
    # shows the outcome itself (instagram_connect: EMBEDDED ADMIN). The owner
    # token proves the browser is the store owner's (merchant_session.py).
    connect_url = instagram_connect._url(
        "instagram/connect?" + urllib.parse.urlencode({"shop": shop, "t": merchant_session.issue(shop)})
    )
    connected = row is not None and row.is_active
    if not connected:
        return {"available": True, "connected": False, "account": None, "connect_url": connect_url}
    return {
        "available": True,
        "connected": True,
        "account": row.display_name or row.external_account_id,
        "page_name": row.page_name,
        "connected_by": row.connected_by,
        # No saved token, or Meta rejected it: replies can't be sent until
        # the merchant connects again.
        "needs_reconnect": row.needs_reconnect,
        "settings": row.get_settings(),
        "connect_url": connect_url,
    }


# ── is the chat embed on? ────────────────────────────────────────────────────
# Read from the live theme's config/settings_data.json (read_themes). Theme app
# embeds are blocks there whose type names our block handle, e.g.
#   "shopify://apps/<app>/blocks/miraq_widget/<id>": {"type": ..., "disabled": false}
# Any problem reading it is "unknown": the page then shows only the Turn on
# link, never a wrong "Off".

_THEME_SETTINGS_QUERY = """
query MiraqEmbedState {
  themes(first: 1, roles: [MAIN]) {
    nodes {
      files(filenames: ["config/settings_data.json"], first: 1) {
        nodes { body { ... on OnlineStoreThemeFileBodyText { content } } }
      }
    }
  }
}
"""


def _strip_header_comment(text: str) -> str:
    """Shopify writes a /* ... */ notice above the JSON in theme settings files."""
    text = (text or "").lstrip()
    if text.startswith("/*"):
        end = text.find("*/")
        text = text[end + 2:] if end != -1 else ""
    return text


def embed_on(settings_data: dict) -> bool:
    current = settings_data.get("current")
    if not isinstance(current, dict):
        return False  # a preset name: no app embeds switched on
    for block in (current.get("blocks") or {}).values():
        if (isinstance(block, dict)
                and f"/blocks/{_EMBED_BLOCK_HANDLE}/" in str(block.get("type") or "")
                and not block.get("disabled", False)):
            return True
    return False


def _widget_state(shop: str) -> str:
    """"on" | "off" | "unknown" for the storefront chat embed in the live theme."""
    try:
        row = db.session.get(ShopifyToken, shop)
        if row is None or "read_themes" not in (row.scope or ""):
            return "unknown"
        resp = http_requests.post(
            f"https://{shop}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
            json={"query": _THEME_SETTINGS_QUERY},
            headers={"Content-Type": "application/json", "X-Shopify-Access-Token": row.access_token},
            timeout=5,
        )
        data = resp.json() if resp.ok else {}
        if not data or data.get("errors"):
            logger.warning(f"shopify admin: theme settings unavailable | shop={shop} | "
                           f"HTTP {resp.status_code} {str(data.get('errors'))[:200] if data else ''}")
            return "unknown"
        themes = ((data.get("data") or {}).get("themes") or {}).get("nodes") or []
        files = ((themes[0].get("files") or {}).get("nodes") or []) if themes else []
        content = (files[0].get("body") or {}).get("content") if files else None
        if content is None:
            return "unknown"
        return "on" if embed_on(json.loads(_strip_header_comment(content))) else "off"
    except Exception as e:  # never let this break the page
        logger.warning(f"shopify admin: widget state check failed | shop={shop} | {e}")
        return "unknown"


def _status_payload(shop: str, app):
    from store_docs.shopify_fetch import saved_choices
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    return {
        "shop": shop,
        "setup": _setup_state(tenant),
        "embed_url": (
            f"https://{shop}/admin/themes/current/editor?context=apps"
            f"&activateAppId={app.client_id}/{_EMBED_BLOCK_HANDLE}"
        ),
        "widget": _widget_state(shop),
        "instagram": _instagram(shop, tenant),
        # Embedded Signup runs on MiraQ's own page, opened in a pop-up
        # (routes/whatsapp_connect.py); the page refreshes when it closes.
        "whatsapp": whatsapp_connect.status(tenant, shop),
        # "saved": the merchant has checked and saved Store Info (a setup step on Home).
        "store_docs": {"available": _store_docs_offered(shop) and tenant is not None
                       and tenant.status != "archived",
                       "saved": tenant is not None and saved_choices(tenant) is not None},
        "handoff": {"available": _handoff_offered(shop) and tenant is not None
                    and tenant.status != "archived"},
        "support": {k: v for k, v in _SUPPORT.items() if v},
    }


@shopify_admin_bp.route("/shopify/admin/status", methods=["GET"])
def admin_status():
    shop, app, token = _session()
    if shop is None:
        return token  # _session() returns the 401 response in the token slot

    with _install_lock(shop) as locked:
        if not locked:
            return _busy()
        error = _ensure_installed(shop, app, token)
        if error:
            return error
        return jsonify(_status_payload(shop, app)), 200


@shopify_admin_bp.route("/shopify/admin/retry", methods=["POST"])
def admin_retry():
    """Re-run setup for a store whose database setup or catalog build failed."""
    shop, app, token = _session()
    if shop is None:
        return token

    with _install_lock(shop) as locked:
        if not locked:
            return _busy()
        error = _ensure_installed(shop, app, token)
        if error:
            return error
        tenant = Tenant.query.filter_by(shopify_domain=shop).first()
        if tenant is not None and tenant.status == "provision_failed":
            logger.info(f"shopify admin: retrying setup | shop={shop}")
            error = provision_tenant(shop)
            if error:
                return error
        return jsonify(_status_payload(shop, app)), 200


def _start_connect(connection, name: str):
    """{"connect_url"} for the pop-up. The custom apps' page asks for it when
    the merchant clicks Connect; the public app's page reads the same link from
    the status."""
    shop, _app, token = _session()
    if shop is None:
        return token
    url = connection(shop, Tenant.query.filter_by(shopify_domain=shop).first()).get("connect_url")
    if not url:
        return jsonify({"error": f"{name} isn't available for your store."}), 404
    return jsonify({"connect_url": url}), 200


@shopify_admin_bp.route("/shopify/admin/instagram/start", methods=["POST"])
def admin_instagram_start():
    return _start_connect(_instagram, "Instagram")


@shopify_admin_bp.route("/shopify/admin/whatsapp/start", methods=["POST"])
def admin_whatsapp_start():
    return _start_connect(lambda shop, tenant: whatsapp_connect.status(tenant, shop), "WhatsApp")


@shopify_admin_bp.route("/shopify/admin/instagram/disconnect", methods=["POST"])
def admin_instagram_disconnect():
    shop, app, token = _session()
    if shop is None:
        return token

    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return jsonify({"error": "store not found"}), 404
    removed = instagram_connect.disconnect_store(tenant)  # unsubscribes the Page first
    logger.info(f"shopify admin: instagram disconnected | shop={shop} removed={removed}")
    return jsonify(_status_payload(shop, app)), 200


@shopify_admin_bp.route("/shopify/admin/whatsapp/settings", methods=["POST"])
def admin_whatsapp_settings():
    """Save the WhatsApp switch. Body: {"text_only": bool}."""
    shop, app, token = _session()
    if shop is None:
        return token
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return jsonify({"error": "store not found"}), 404
    if not whatsapp_connect.update_settings(tenant, request.get_json(silent=True) or {}):
        return jsonify({"error": "whatsapp not connected"}), 404
    logger.info(f"shopify admin: whatsapp settings | shop={shop}")
    return jsonify(_status_payload(shop, app)), 200


@shopify_admin_bp.route("/shopify/admin/whatsapp/disconnect", methods=["POST"])
def admin_whatsapp_disconnect():
    shop, app, token = _session()
    if shop is None:
        return token

    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return jsonify({"error": "store not found"}), 404
    removed = whatsapp_connect.disconnect_store(tenant)  # unsubscribes the WABA first
    logger.info(f"shopify admin: whatsapp disconnected | shop={shop} removed={removed}")
    return jsonify(_status_payload(shop, app)), 200


@shopify_admin_bp.route("/shopify/admin/instagram/settings", methods=["POST"])
def admin_instagram_settings():
    """Save the Instagram switches. Body: any of {ai_replies, text_only} as booleans."""
    shop, app, token = _session()
    if shop is None:
        return token
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return jsonify({"error": "store not found"}), 404
    row = (ChannelConnection.query
           .filter_by(tenant_id=tenant.tenant_id, channel="instagram")
           .order_by(ChannelConnection.updated_at.desc())
           .first())
    if row is None:
        return jsonify({"error": "instagram not connected"}), 404
    row.update_settings(request.get_json(silent=True) or {})
    db.session.commit()
    logger.info(f"shopify admin: instagram settings | shop={shop} settings={row.get_settings()}")
    return jsonify(_status_payload(shop, app)), 200


@shopify_admin_bp.route("/shopify/admin/instagram/attempt", methods=["GET"])
def admin_instagram_attempt():
    """
    Where a connect started from this page stands: waiting, expired, or its
    outcome (connected, choose + account labels, cancelled, no_account,
    taken, failed, error). The page asks every few seconds while it waits.
    """
    shop, app, token = _session()
    if shop is None:
        return token
    attempt = instagram_connect.attempt_param(request.args.get("id"))
    if not attempt:
        return jsonify({"error": "bad_attempt"}), 400
    return jsonify(instagram_connect.attempt_view(shop, attempt)), 200


@shopify_admin_bp.route("/shopify/admin/instagram/choose", methods=["POST"])
def admin_instagram_choose():
    """Connect the account chosen from a "choose" outcome. Body: {attempt, account}."""
    shop, app, token = _session()
    if shop is None:
        return token
    body = request.get_json(silent=True) or {}
    attempt = instagram_connect.attempt_param(body.get("attempt"))
    account = str(body.get("account") or "").strip()
    if not attempt or not account:
        return jsonify({"error": "bad_request"}), 400
    result = instagram_connect.choose_for_attempt(shop, attempt, account)
    logger.info(f"shopify admin: instagram account chosen | shop={shop} status={result['status']}")
    return jsonify({"attempt": result, "status": _status_payload(shop, app)}), 200


# ── conversations (read-only) ────────────────────────────────────────────────

_CONV_PAGE_DEFAULT = 25
_CONV_PAGE_MAX = 50
_PREVIEW_CHARS = 120
_TRANSCRIPT_MAX_MESSAGES = 500


def _bind_store_db(shop: str):
    """
    (tenant, None) with per-store models (Conversation, Message) pointed at
    this store's database; (None, None) when the store has no database name
    yet; (None, response) when the store is unknown or uninstalled (its
    database is dropped after uninstall).

    No database-exists check: tenant_db_provisioner.list_existing_databases
    answers "none" when it can't connect, which would show a merchant an empty
    list instead of an error. A missing database fails the query instead; see
    _query_failed for what the route answers.
    """
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return None, (jsonify({"error": "store not found"}), 404)
    if not tenant.db_name:
        return None, None
    # Imported here, as in shopify_compliance._bind, to keep module load light.
    from store_registry import bind_tenant_db
    bind_tenant_db(tenant)
    return tenant, None


def _query_failed(shop: str, tenant, e: Exception, empty):
    """
    A store whose setup failed may never have got its database: that is "no
    chats", not an error. For any other store a failed query is an outage, so
    the page shows an error rather than an empty list.
    """
    db.session.rollback()
    if tenant.status == "provision_failed":
        logger.info(f"shopify admin: no chats for a store whose setup failed | shop={shop} | {type(e).__name__}")
        return empty
    logger.error(f"shopify admin: conversations unavailable | shop={shop} | {type(e).__name__}: {e}")
    return jsonify({"error": "conversations_unavailable"}), 503


def _preview(text_value: str) -> str:
    """First question, whitespace collapsed and cut to _PREVIEW_CHARS."""
    flat = " ".join((text_value or "").split())
    if len(flat) <= _PREVIEW_CHARS:
        return flat
    return flat[: _PREVIEW_CHARS - 1].rstrip() + "…"


def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def _encode_cursor(conv) -> str:
    """
    "<microseconds since 1970>|<conversation id>": exact (Postgres keeps
    microseconds) and URL-safe — an ISO time's "+00:00" turns into a space in
    a query string.
    """
    at = conv.updated_at
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return f"{(at - _EPOCH) // _MICROSECOND}|{conv.id}"


def _decode_cursor(raw: str):
    """(updated_at, id) from a cursor, or None if it isn't one."""
    micros, sep, conv_id = (raw or "").partition("|")
    if not sep or not micros.isdigit():
        return None
    try:
        return _EPOCH + int(micros) * _MICROSECOND, uuid.UUID(conv_id)
    except (ValueError, OverflowError):
        return None


def _channel_arg():
    """(channel, None) from ?channel= (None: all channels), or (None, error response)."""
    raw = (request.args.get("channel") or "").strip().lower()
    if raw and raw not in admin_overview.CHANNELS:
        return None, (jsonify({"error": "invalid channel"}), 400)
    return raw or None, None


def _page_size(raw) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return _CONV_PAGE_DEFAULT
    return max(1, min(n, _CONV_PAGE_MAX))


def _list_conversations(cursor, limit: int, channel=None):
    """
    One page of conversations, most recent activity first, plus has_more.
    channel: only that channel's chats.
    Only conversations where the shopper actually asked something. Must run
    after _bind_store_db.
    """
    q = Conversation.query.filter(Conversation.messages.any(Message.role == "user"))
    if channel:
        q = q.filter(Conversation.channel == channel)
    if cursor is not None:
        at, conv_id = cursor
        q = q.filter(or_(
            Conversation.updated_at < at,
            and_(Conversation.updated_at == at, Conversation.id < conv_id),
        ))
    rows = (q.order_by(Conversation.updated_at.desc(), Conversation.id.desc())
             .limit(limit + 1).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    ids = [c.id for c in rows]
    if not ids:
        return [], False

    counts = dict(
        db.session.query(Message.conversation_id, func.count(Message.id))
        .filter(Message.conversation_id.in_(ids))
        .group_by(Message.conversation_id)
        .all()
    )
    ranked = (
        db.session.query(
            Message.conversation_id,
            Message.content,
            func.row_number().over(
                partition_by=Message.conversation_id,
                order_by=(Message.created_at, Message.id),
            ).label("n"),
        )
        .filter(Message.conversation_id.in_(ids), Message.role == "user")
        .subquery()
    )
    firsts = dict(
        db.session.query(ranked.c.conversation_id, ranked.c.content)
        .filter(ranked.c.n == 1)
        .all()
    )
    return [
        {
            "id": str(c.id),
            "started_at": _iso(c.created_at),
            "last_active_at": _iso(c.updated_at),
            "customer_id": c.customer_id or None,
            "channel": c.channel,
            "message_count": int(counts.get(c.id, 0)),
            "first_question": _preview(firsts.get(c.id, "")),
            "cursor": _encode_cursor(c),
        }
        for c in rows
    ], has_more


def _transcript(conv_id):
    """The conversation and its messages (the latest _TRANSCRIPT_MAX_MESSAGES,
    oldest first), or None. Must run after _bind_store_db."""
    conv = db.session.get(Conversation, conv_id)
    if conv is None:
        return None
    msgs = (Message.query
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(_TRANSCRIPT_MAX_MESSAGES + 1)
            .all())
    truncated = len(msgs) > _TRANSCRIPT_MAX_MESSAGES
    out = []
    for msg in reversed(msgs[:_TRANSCRIPT_MAX_MESSAGES]):
        meta = msg.metadata_json if isinstance(msg.metadata_json, dict) else {}
        products = meta.get("products")
        out.append({
            "from": "shopper" if msg.role == "user" else "miraq",
            "text": msg.content or "",
            "sent_at": _iso(msg.created_at),
            # Product cards aren't sent, only how many the shopper saw.
            "products_shown": len(products) if isinstance(products, list) else 0,
        })
    return {
        "id": str(conv.id),
        "started_at": _iso(conv.created_at),
        "customer_id": conv.customer_id or None,
        "channel": conv.channel,
        "messages": out,
        "truncated": truncated,
    }


@shopify_admin_bp.route("/shopify/admin/conversations", methods=["GET"])
def admin_conversations():
    """?before=<cursor of the last row shown>&limit=<1..50>&channel=<website|instagram|whatsapp>"""
    shop, _app, token = _session()
    if shop is None:
        return token

    raw_before = request.args.get("before")
    cursor = _decode_cursor(raw_before) if raw_before else None
    if raw_before and cursor is None:
        return jsonify({"error": "invalid cursor"}), 400
    channel, error = _channel_arg()
    if error:
        return error

    tenant, error = _bind_store_db(shop)
    if error:
        return error
    if tenant is None:
        return jsonify({"conversations": [], "has_more": False}), 200

    try:
        rows, has_more = _list_conversations(cursor, _page_size(request.args.get("limit")), channel)
    except SQLAlchemyError as e:
        return _query_failed(shop, tenant, e, (jsonify({"conversations": [], "has_more": False}), 200))
    resp = jsonify({"conversations": rows, "has_more": has_more})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@shopify_admin_bp.route("/shopify/admin/conversations/<uuid:conversation_id>", methods=["GET"])
def admin_conversation(conversation_id):
    shop, _app, token = _session()
    if shop is None:
        return token

    tenant, error = _bind_store_db(shop)
    if error:
        return error
    try:
        found = _transcript(conversation_id) if tenant is not None else None
    except SQLAlchemyError as e:
        return _query_failed(shop, tenant, e, (jsonify({"error": "conversation not found"}), 404))
    if found is None:
        return jsonify({"error": "conversation not found"}), 404
    resp = jsonify(found)
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@shopify_admin_bp.route("/shopify/admin/overview", methods=["GET"])
def admin_overview_numbers():
    """?days=<7|30>&channel=<website|instagram|whatsapp>"""
    shop, _app, token = _session()
    if shop is None:
        return token
    channel, error = _channel_arg()
    if error:
        return error
    raw_days = request.args.get("days") or "30"
    if raw_days not in ("7", "30"):
        return jsonify({"error": "invalid days"}), 400
    days = int(raw_days)

    # The days are the store's own, so learn its time zone before binding.
    tenant, error = _replies_tenant(shop)
    if error:
        return error
    bound, error = _bind_store_db(shop)
    if error:
        return error
    try:
        numbers = (admin_overview.numbers(tenant, days, channel) if bound is not None
                   else admin_overview.no_numbers(tenant, days))
    except SQLAlchemyError as e:
        failed = _query_failed(shop, tenant, e, None)
        if failed is not None:
            return failed
        numbers = admin_overview.no_numbers(tenant, days)
    resp = jsonify({"days": days, "channel": channel, **numbers,
                    "knowledge": admin_overview.knowledge(tenant)})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


# ── Store Info and documents (all apps) ──────────────────────────────────────
#
# The Shopify counterpart of the WordPress plugin's Store Info tab: pick the
# policy or page the chat quotes for Shipping / Returns & Refunds / FAQ
# (store_docs/shopify_fetch.py), and upload Word documents
# (store_docs/uploads.py). Offered in the custom apps and the public app.

def _store_docs_offered(shop: str) -> bool:
    return True


def _docs_tenant(shop: str):
    """(tenant, None) for a store that can use Store Info, else (None, error response)."""
    if not _store_docs_offered(shop):
        return None, (jsonify({"error": "not_available"}), 404)
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return None, (jsonify({"error": "store not found"}), 404)
    if not tenant.db_name:
        return None, (jsonify({"error": "MiraQ is still setting up your store. Try again in a few minutes."}), 409)
    return tenant, None


def _refresh_routing(tenant) -> None:
    """Rebuild the store's document index now, so a change is searchable at once."""
    try:
        from doc_routing.context import refresh
        from store_registry import get_tenant_registry
        refresh(tenant, get_tenant_registry().get_loader(tenant))
    except Exception as e:
        logger.warning(f"shopify admin: doc routing refresh failed | shop={tenant.shopify_domain} | {e}")


def _store_info_payload(tenant):
    """(payload, None) or (None, error response)."""
    from store_docs import shopify_fetch
    try:
        data = shopify_fetch.sources(tenant)
    except shopify_fetch.NeedsPermission:
        return {"needs_permission": True}, None
    except Exception as e:
        db.session.rollback()
        logger.warning(f"shopify admin: store info unavailable | shop={tenant.shopify_domain} | "
                       f"{type(e).__name__}: {e}")
        return None, (jsonify({"error": "MiraQ couldn't read your store's pages right now. Try again."}), 503)
    data["needs_permission"] = False
    data["checked_at"] = ((tenant.features or {}).get("store_docs") or {}).get("checked_at")
    return data, None


@shopify_admin_bp.route("/shopify/admin/store-info", methods=["GET"])
def admin_store_info():
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    data, err = _store_info_payload(tenant)
    return err or (jsonify(data), 200)


@shopify_admin_bp.route("/shopify/admin/store-info", methods=["POST"])
def admin_store_info_save():
    """Save the picks, then fetch the chosen content and rebuild the index.
    Body: {"shipping": "...", "returns": "...", "faq": "...", "privacy": "..."}, each "" (none),
    "policy:<TYPE>" or "page:<id>"."""
    from store_docs import shopify_fetch
    from store_docs.storage import KINDS
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "malformed payload"}), 400
    choices = {k: str(body.get(k) or "") for k in KINDS}
    if not all(shopify_fetch.valid_choice(v) for v in choices.values()):
        return jsonify({"error": "malformed payload"}), 400
    shopify_fetch.save_choices(tenant, choices)
    shopify_fetch.fetch_and_store(tenant, reason="saved")
    _refresh_routing(tenant)
    logger.info(f"shopify admin: store info saved | shop={shop} choices={choices}")
    data, err = _store_info_payload(tenant)
    return err or (jsonify(data), 200)


@shopify_admin_bp.route("/shopify/admin/store-info/refresh", methods=["POST"])
def admin_store_info_refresh():
    """Fetch the chosen policies/pages again now (after editing them in Shopify)."""
    from store_docs import shopify_fetch
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    shopify_fetch.fetch_and_store(tenant, reason="refresh")
    _refresh_routing(tenant)
    data, err = _store_info_payload(tenant)
    return err or (jsonify(data), 200)


@shopify_admin_bp.route("/shopify/admin/documents", methods=["GET"])
def admin_documents():
    from store_docs import uploads
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    try:
        return jsonify({"documents": uploads.list_uploads(tenant), "usage": uploads.usage(tenant)}), 200
    except Exception as e:
        logger.error(f"shopify admin: documents unavailable | shop={shop} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't load your documents right now. Try again."}), 503


@shopify_admin_bp.route("/shopify/admin/documents", methods=["POST"])
def admin_documents_upload():
    """Body: {"filename", "title" (optional), "content_b64"}; same rules as the
    WordPress plugin's upload (store_docs/uploads.py)."""
    import base64
    import binascii
    from store_docs import uploads
    if (request.content_length or 0) > uploads.MAX_TOTAL_BYTES * 4 // 3 + 64 * 1024:
        return jsonify({"error": f"Documents can be up to {uploads._mb(uploads.MAX_TOTAL_BYTES)} in total."}), 413
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("content_b64"), str):
        return jsonify({"error": "malformed payload"}), 400
    try:
        data = base64.b64decode(body["content_b64"], validate=True)
    except (binascii.Error, ValueError):
        return jsonify({"error": "malformed payload"}), 400
    try:
        saved = uploads.add_upload(tenant, str(body.get("filename") or ""), data,
                                   title=str(body.get("title") or ""))
    except uploads.UploadError as e:
        logger.info(f"shopify admin: upload refused | shop={shop} | {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error(f"shopify admin: upload failed | shop={shop} | {type(e).__name__}: {e}", exc_info=True)
        return jsonify({"error": "MiraQ couldn't save the document right now. Try again in a minute."}), 503
    _refresh_routing(tenant)
    return jsonify({"document": saved, "documents": uploads.list_uploads(tenant),
                    "usage": uploads.usage(tenant)}), 200


@shopify_admin_bp.route("/shopify/admin/documents/delete", methods=["POST"])
def admin_documents_delete():
    from store_docs import uploads
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _docs_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    upload_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(upload_id, str) or not upload_id:
        return jsonify({"error": "malformed payload"}), 400
    try:
        if uploads.delete_upload(tenant, upload_id):
            _refresh_routing(tenant)
        return jsonify({"documents": uploads.list_uploads(tenant), "usage": uploads.usage(tenant)}), 200
    except Exception as e:
        logger.error(f"shopify admin: delete failed | shop={shop} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't delete the document right now. Try again in a minute."}), 503


# ── Human support (WhatsApp handoff) ─────────────────────────────────────────
# The Shopify counterpart of the WordPress plugin's Support tab: when a shopper
# asks the chat for a person, the chat replies with a WhatsApp click-to-chat
# link to the number set here (handlers/handoff_handler.py). Stored the same
# way as WordPress, tenants.features["handoff"] (handoff_settings.py), with the
# same checks. Custom-distribution apps only for now, like Store Info.

def _handoff_offered(shop: str) -> bool:
    try:
        return bool(app_for_shop(shop).custom)
    except Exception:
        return False


def _handoff_tenant(shop: str):
    """(tenant, None) for a store that can set human support, else (None, error response)."""
    if not _handoff_offered(shop):
        return None, (jsonify({"error": "not_available"}), 404)
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return None, (jsonify({"error": "store not found"}), 404)
    return tenant, None


def _commit_tenant() -> None:
    db.session.commit()


def _handoff_payload(tenant) -> dict:
    import handoff_settings
    from handlers.handoff_handler import build_whatsapp_link
    s = handoff_settings.from_features(tenant.features)
    return {
        "enabled": s.enabled,
        "whatsapp_phone": s.whatsapp_phone,
        "prefill": s.prefill,
        "prefill_max": handoff_settings.PREFILL_MAX_LEN,
        # The link shoppers get, for the page's test link; None while it can't be shown.
        "link": build_whatsapp_link(s.whatsapp_phone, s.prefill) if s.usable else None,
    }


@shopify_admin_bp.route("/shopify/admin/support", methods=["GET"])
def admin_support():
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _handoff_tenant(shop)
    if err:
        return err
    return jsonify(_handoff_payload(tenant)), 200


@shopify_admin_bp.route("/shopify/admin/support", methods=["POST"])
def admin_support_save():
    """Body: {"enabled": bool, "whatsapp_phone": "919876543210", "prefill": "..."}.
    Refuses rather than saving something the chat would treat as "no number"."""
    import handoff_settings
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _handoff_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "malformed payload"}), 400
    clean = handoff_settings.normalize(body)
    phone = clean["whatsapp_phone"]
    if phone and not handoff_settings.is_valid_phone(phone):
        return jsonify({"error": "Enter the WhatsApp number in international format: country code then "
                                 "number, 8 to 15 digits, no leading zero (e.g. 919876543210)."}), 400
    if clean["enabled"] and not phone:
        return jsonify({"error": "Add a WhatsApp number to turn on human support."}), 400
    try:
        handoff_settings.apply_to_tenant(tenant, clean)
        _commit_tenant()
    except Exception as e:
        db.session.rollback()
        logger.error(f"shopify admin: support save failed | shop={shop} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't save your support settings right now. Try again."}), 503
    logger.info(f"shopify admin: support saved | shop={shop} enabled={clean['enabled']} "
                f"usable={handoff_settings.from_features(tenant.features).usable}")
    return jsonify(_handoff_payload(tenant)), 200


# ── Bot replies ──────────────────────────────────────────────────────────────
# The chat's standard messages, which a store can reword (reply_texts.py,
# tenants.features["replies"]). Offered by both apps' backends; only the
# custom app's page shows it for now.

def _replies_tenant(shop: str):
    """(tenant, None) for this store, else (None, error response). Learns the
    store's time zone the first time (edit times show in it)."""
    import store_timezone
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return None, (jsonify({"error": "store not found"}), 404)
    if store_timezone.ensure_shopify(tenant):
        try:
            _commit_tenant()
        except Exception as e:
            db.session.rollback()
            logger.warning(f"shopify admin: store time zone not saved | shop={shop} | {type(e).__name__}: {e}")
    return tenant, None


@shopify_admin_bp.route("/shopify/admin/replies", methods=["GET"])
def admin_replies():
    import reply_texts
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _replies_tenant(shop)
    if err:
        return err
    return jsonify(reply_texts.admin_payload(tenant.features)), 200


@shopify_admin_bp.route("/shopify/admin/replies", methods=["POST"])
def admin_replies_save():
    """Body: {"replies": {key: text}}, only the messages that changed. An
    empty text (or null) puts a message back to its default. If any text breaks
    the rules (reply_texts.validate), nothing is saved and the answer lists
    them: {"error": "...", "errors": {key: message}}. If a text drops a
    recommended placeholder, nothing is saved either, once: a 409 with
    {"error", "notices": {key: notice}}. Saving again with those keys in
    "confirmed" goes through."""
    import reply_texts
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _replies_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    edits = body.get("replies") if isinstance(body, dict) else None
    if not isinstance(edits, dict):
        return jsonify({"error": "malformed payload"}), 400
    who = reply_texts.editor(staff_name(shop, app, token), "shopify")
    try:
        errors = reply_texts.validate(edits)[1]
        if errors:
            return jsonify({"error": "Some messages couldn't be saved. Fix the ones marked and save again.",
                            "errors": errors}), 400
        notices = reply_texts.notices(edits, tenant.features, body.get("confirmed"))
        if notices:
            return jsonify({"error": reply_texts.NOTICE_TEXT, "notices": notices}), 409
        reply_texts.apply_to_tenant(tenant, edits, who)
        _commit_tenant()
    except Exception as e:
        db.session.rollback()
        logger.error(f"shopify admin: replies save failed | shop={shop} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't save your messages right now. Try again."}), 503
    logger.info(f"shopify admin: replies saved | shop={shop} changed={sorted(edits)} "
                f"edited_total={len(reply_texts.overrides_from(tenant.features))}")
    return jsonify(reply_texts.admin_payload(tenant.features)), 200


@shopify_admin_bp.route("/shopify/admin/replies/csv", methods=["GET"])
def admin_replies_csv():
    """{"filename", "content"}: the messages as a CSV file to fill in."""
    import reply_csv
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _replies_tenant(shop)
    if err:
        return err
    return jsonify({"filename": reply_csv.FILENAME, "content": reply_csv.build(tenant.features)}), 200


@shopify_admin_bp.route("/shopify/admin/replies/csv-check", methods=["POST"])
def admin_replies_csv_check():
    """Body: {"content_b64"}, a filled-in CSV. Saves nothing: answers with the
    texts to put in the page's boxes and anything to fix (reply_csv.check_upload).
    A file that can't be used at all gets {"error"} with a 400."""
    import base64
    import binascii
    import reply_csv
    if (request.content_length or 0) > reply_csv.MAX_BYTES * 4 // 3 + 64 * 1024:
        return jsonify({"error": "The file can be up to 1 MB."}), 413
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _replies_tenant(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("content_b64"), str):
        return jsonify({"error": "malformed payload"}), 400
    try:
        data = base64.b64decode(body["content_b64"], validate=True)
    except (binascii.Error, ValueError):
        return jsonify({"error": "malformed payload"}), 400
    try:
        result = reply_csv.check_upload(data, tenant.features, staff_name(shop, app, token))
    except reply_csv.CsvError as e:
        logger.info(f"shopify admin: replies csv refused | shop={shop} | {e}")
        return jsonify({"error": str(e)}), 400
    logger.info(f"shopify admin: replies csv read | shop={shop} changed={result['changed']} "
                f"problems={len(result['problems'])}")
    return jsonify(result), 200


# ── WhatsApp store admins (channel_admin.py) ─────────────────────────────────

@shopify_admin_bp.route("/shopify/admin/channel-admins", methods=["GET"])
def admin_channel_admins():
    """{"admins": [{id, channel, number, name, linked_at, expires_at, active}]}."""
    import channel_admin
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _bind_store_db(shop)
    if err:
        return err
    if tenant is None:
        return jsonify({"admins": []}), 200
    channel_admin.ensure_tables(tenant)
    return jsonify({"admins": channel_admin.list_admins()}), 200


@shopify_admin_bp.route("/shopify/admin/channel-admins/remove", methods=["POST"])
def admin_channel_admins_remove():
    import channel_admin
    shop, app, token = _session()
    if shop is None:
        return token
    tenant, err = _bind_store_db(shop)
    if err:
        return err
    body = request.get_json(silent=True)
    admin_id = body.get("id") if isinstance(body, dict) else None
    if tenant is None or not isinstance(admin_id, str):
        return jsonify({"error": "not found"}), 404
    channel_admin.ensure_tables(tenant)
    if not channel_admin.remove_admin(admin_id):
        return jsonify({"error": "not found"}), 404
    logger.info(f"shopify admin: WhatsApp admin removed | shop={shop}")
    return jsonify({"admins": channel_admin.list_admins()}), 200
