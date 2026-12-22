"""
routes/shopify_oauth.py — Shopify app install (authorization code grant).

This is the Shopify equivalent of /activate-free: it is what CREATES a Shopify
tenant. Until it existed nothing in the backend ever wrote Tenant.shopify_domain,
so a merchant could install the app and still have no tenant row, and every
storefront request would 400.

  GET /shopify/install?shop=<store>.myshopify.com
      Entry point. Shopify opens the app's application_url with ?shop= when a
      merchant installs from the App Store or the Partner dashboard; that URL
      should point here (or redirect here). Sends the merchant to their own
      store's OAuth consent screen.

  GET /shopify/auth/callback?code=...&shop=...&hmac=...&state=...
      Declared in shopify.app.*.toml as the redirect_url. Verifies the query
      HMAC and our own state nonce, exchanges the code for an offline Admin API
      token, creates (or re-activates) the tenant + its database, stores the
      token, and kicks off the catalog build.

  GET /installed
      Plain landing page, so application_url resolves to something after the
      install instead of a 404.

CUSTOM-DISTRIBUTION APPS
------------------------
The two routes above serve the public app (credentials in .env). A custom
app has its own client id/secret (registered via /admin/shopify-apps, stored
in shopify_apps) and its own pair of routes, with the client id in the path:

  GET /shopify/install/<client_id>          <- that app's application_url
  GET /shopify/auth/callback/<client_id>    <- that app's redirect_urls entry

The client id in the URL decides whose secret signs the state and verifies
the callback HMAC, whose credentials exchange the code, and which app the
store is bound to afterwards (shopify_apps.record_install). A public-app
install can never be routed to a custom app or the other way round.

WHY THE CODE GRANT, NOT client_credentials
------------------------------------------
store_loader/shopify_token_manager.py mints tokens with the client_credentials
grant. That grant only works for stores inside your own Partner organisation,
so it cannot serve a distributable app — which is exactly what the app's toml
comment says. The token minted here is an EXPIRING offline token (expiring=1):
Shopify no longer accepts non-expiring ones on the Admin API. It comes with a
rotating refresh token, which the token manager uses to renew it.

SECURITY
--------
Three checks, all required:
  * shop must match the myshopify.com pattern — this value ends up in a URL we
    POST credentials to, so an unvalidated one is an open redirect at best.
  * hmac over the query string, keyed with the app secret. Proves Shopify sent
    the callback.
  * state, a timestamp signed with the same secret. Proves the callback belongs
    to an install WE started, and expires after 10 minutes. Stateless on
    purpose: no session store, and a multi-worker deployment cannot lose it.
"""

import base64
import hashlib
import hmac
import html
import os
import re
import time
import urllib.parse
import uuid as uuid_mod
from datetime import datetime, timedelta, timezone

import requests as http_requests
from flask import Blueprint, current_app, jsonify, redirect, request

from app_config import SHOPIFY_API_VERSION
from chat_logger import get_logger
from models import db, Tenant
from models.shopify_token import ShopifyToken
from routes.provisioning import (
    _create_tenant_schema,
    _derive_db_name,
    _start_background_build,
)
from tenant_db_provisioner import ensure_tenant_database, TenantDBProvisionError
import merchant_session
from routes.instagram_connect import instagram_section_html, is_offered as instagram_offered
from shopify_apps import (

    app_for_install,
    admin_app_url,
    app_for_shop,
    callback_path,
    install_path,
    is_embedded,
    record_install,
)

logger = get_logger("miraq_chat")

shopify_oauth_bp = Blueprint("shopify_oauth", __name__)

# Scopes must match [access_scopes] in shopify.app.*.toml EXACTLY. Shopify
# compares the granted scope set against what the app declares; a mismatch
# re-prompts the merchant on every request.
#
#   read_customers / read_orders / read_products   Admin API (catalog, orders)
#   customer_read_customers                        Customer Account API — the
#                                                  channel sign-in reads the
#                                                  customer's id + email
#   read_themes                                    the admin page reads the live
#                                                  theme's settings to show
#                                                  whether the chat embed is on
#
# write_draft_orders is deliberately NOT here: reorders go through a cart
# permalink (shopify_orders_executor.build_reorder_checkout_url), and App Store
# apps may not create unpaid orders from chat.
#
# SHOPIFY_SCOPES is the custom apps' list (their tomls declare it). The public
# app's list, PUBLIC_APP_SCOPES, is the same minus customer_read_customers:
# only the Instagram/WhatsApp customer sign-in uses it, and channel connect is
# hidden in the public app (INSTAGRAM_PUBLIC_APP), so the App Store app doesn't
# ask for customer names and emails it never reads. When Instagram ships in
# the public app, add it back here AND in shopify.app.miraq-multi.toml.
# SHOPIFY_SCOPES / SHOPIFY_PUBLIC_SCOPES in .env override these only for a
# deploy whose toml genuinely differs — change both together.
#
# read_legal_policies and read_online_store_pages are the Store Info section
# (store_docs/shopify_fetch.py), in the custom apps and the public app: the
# store's Shopify policies and Online Store pages, quoted when shoppers ask
# about shipping, returns or FAQs. The public app's toml
# (shopify.app.miraq-multi.toml) must declare them too.
_DEFAULT_SHOPIFY_SCOPES = ("read_customers,read_orders,read_products,customer_read_customers,read_themes,"
                           "read_legal_policies,read_online_store_pages")
_DEFAULT_PUBLIC_APP_SCOPES = ("read_customers,read_orders,read_products,read_themes,"
                              "read_legal_policies,read_online_store_pages")
SHOPIFY_SCOPES = ",".join(
    s.strip() for s in os.getenv("SHOPIFY_SCOPES", _DEFAULT_SHOPIFY_SCOPES).split(",") if s.strip()
)
PUBLIC_APP_SCOPES = ",".join(
    s.strip() for s in os.getenv("SHOPIFY_PUBLIC_SCOPES", _DEFAULT_PUBLIC_APP_SCOPES).split(",") if s.strip()
)


def scopes_for(app) -> str:
    """The scopes `app`'s toml declares: a custom app's list, else the public app's."""
    return SHOPIFY_SCOPES if getattr(app, "custom", False) else PUBLIC_APP_SCOPES


def _scope_set(scopes: str) -> frozenset:
    return frozenset(s.strip() for s in (scopes or "").split(",") if s.strip())


def missing_scopes(granted: str, app) -> frozenset:
    """Scopes `app` requests that Shopify did not grant (a write scope covers its read)."""
    have = _scope_set(granted)
    implied = {"read_" + s[len("write_"):] for s in have if s.startswith("write_")}
    implied |= {"customer_read_" + s[len("customer_write_"):] for s in have if s.startswith("customer_write_")}
    return _scope_set(scopes_for(app)) - have - implied

# Public base URL of THIS backend, exactly as Shopify sees it — e.g.
#   SHOPIFY_APP_BASE_URL=https://silfratech.in/chatbot-shopify-multi/api
#
# Every URL this module hands to Shopify or to the merchant's browser is built
# from it. It cannot be derived from the request: behind the reverse proxy the
# app sees neither the /chatbot-shopify-multi/api prefix nor the https scheme
# (there is no ProxyFix), so request.url_root comes out as something like
# http://127.0.0.1:5009/. That broke two things:
#   * redirect_uri — Shopify requires it to match an entry in the toml's
#     redirect_urls EXACTLY, so every install failed at the consent screen
#     with "redirect_uri is not whitelisted".
#   * the post-install and retry redirects, which were root-relative
#     ("/installed") and so sent the merchant to https://silfratech.in/installed,
#     outside the app entirely.
# Falls back to url_root only so local testing without the variable still
# works; a deployed backend must set it.
SHOPIFY_APP_BASE_URL = os.getenv("SHOPIFY_APP_BASE_URL", "").rstrip("/")

# Handle of the storefront app embed, used for the theme editor deep link:
# the block's file name in extensions/miraq-commerce-agent/blocks/.
_EMBED_BLOCK_HANDLE = "miraq_widget"


def _app_url(path: str) -> str:
    """Absolute URL for one of this module's routes."""
    base = SHOPIFY_APP_BASE_URL or request.url_root.rstrip("/")
    return f"{base}/{path.lstrip('/')}"


_STATE_MAX_AGE_SECONDS = 600
_SHOP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com$")



def _valid_shop(shop: str) -> bool:
    return bool(_SHOP_RE.match(shop or ""))


def _verify_oauth_hmac(args, client_secret: str) -> bool:
    """
    Verify the `hmac` parameter on an OAuth request.

    NOT the same scheme as the App Proxy signature (ecommerce/shopify_proxy.py):
    there the pairs are concatenated with no separator and the parameter is
    called `signature`; here they are joined with '&' and it is called `hmac`.
    Mixing them up produces a mismatch on every request.
    """
    if not client_secret:
        logger.error("shopify oauth: app client secret is not configured")
        return False

    supplied = args.get("hmac", "")
    if not supplied:
        return False

    pairs = sorted(
        f"{k}={v}"
        for k, v in args.items(multi=False)
        if k not in ("hmac", "signature")
    )
    expected = hmac.new(
        client_secret.encode("utf-8"),
        "&".join(pairs).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, supplied)


def _make_state(shop: str, client_secret: str) -> str:
    """Signed, stateless nonce: <timestamp>.<hmac(timestamp:shop)>."""
    return _make_state_for_ts(str(int(time.time())), shop, client_secret)


def _valid_state(state: str, shop: str, client_secret: str) -> bool:
    try:
        ts, _ = (state or "").split(".", 1)
        age = time.time() - int(ts)
    except (ValueError, AttributeError, TypeError):
        return False
    if age > _STATE_MAX_AGE_SECONDS or age < -60:
        return False
    return hmac.compare_digest(_make_state_for_ts(ts, shop, client_secret), state)


def _make_state_for_ts(ts: str, shop: str, client_secret: str) -> str:
    digest = hmac.new(
        client_secret.encode("utf-8"),
        f"{ts}:{shop}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{ts}.{base64.urlsafe_b64encode(digest).decode().rstrip('=')}"


def _generate_shop_token() -> str:
    """
    A licence id for a Shopify tenant.

    Storefront requests identify themselves with a signed App Proxy `shop`
    parameter rather than this value (see store_registry), so it is not on the
    hot path — but Tenant.license_id is the handle every admin tool, log line
    and diagnostic endpoint uses, and a NULL one would make those useless.
    """
    import secrets
    return "mq_shop_" + secrets.token_urlsafe(24)


_ADMIN_OPEN_MAX_AGE_SECONDS = 600


def _fresh_admin_open(args) -> bool:
    """Shopify's signed `timestamp` on an app open is recent (call after the hmac check)."""
    try:
        age = time.time() - int(args.get("timestamp", ""))
    except (TypeError, ValueError):
        return False
    return -60 <= age <= _ADMIN_OPEN_MAX_AGE_SECONDS


def _install_is_healthy(shop: str, app) -> bool:
    """
    True when this store is already fully installed through `app` and needs
    nothing from OAuth: tenant active, a working token, every scope granted.

    application_url points at /shopify/install, so EVERY time a merchant opens
    the app from Shopify admin it lands here. Without this check each open went
    through OAuth (auto-approved), and the callback then re-ran the schema step,
    set the store to warming and rebuilt the whole catalog. Anything less than
    healthy still goes through OAuth, which is what repairs it.
    """
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status != "active":
        return False
    if app_for_shop(shop).client_id != app.client_id:
        return False
    token_row = db.session.get(ShopifyToken, shop)
    if token_row is None or not token_row.refresh_token or token_row.last_error:
        return False
    refresh_expires = token_row.refresh_token_expires_at
    if refresh_expires is not None:
        if refresh_expires.tzinfo is None:
            refresh_expires = refresh_expires.replace(tzinfo=timezone.utc)
        if refresh_expires <= datetime.now(timezone.utc):
            return False
    return not missing_scopes(token_row.scope or "", app)


def _app_page_redirect(shop: str):
    """
    The app page. Embedded app: inside the Shopify admin. Custom app:
    /installed, carrying a signed owner token (merchant_session.py).
    """
    app = app_for_shop(shop)
    if is_embedded(app):
        return redirect(admin_app_url(shop, app), code=302)
    query = urllib.parse.urlencode({"shop": shop, "t": merchant_session.issue(shop)})
    return redirect(_app_url(f"installed?{query}"), code=302)


def _app_or_error(client_id, shop: str, where: str):
    """(app, None) for the app named by the route, or (None, error response)."""
    app = app_for_install(client_id)
    if app is None:
        logger.warning(f"shopify {where}: unknown custom app | client_id={client_id!r} shop={shop!r}")
        return None, (jsonify({"error": "unknown app"}), 404)
    if not app.configured:
        logger.error(f"shopify {where}: app credentials not configured | client_id={client_id!r}")
        return None, (jsonify({"error": "app not configured"}), 500)
    if app.custom and app.shops and shop not in app.shops:
        # Shopify only lets the store(s) it was created for install a custom
        # app anyway; this keeps a mis-pasted install link from creating a
        # tenant bound to the wrong app.
        logger.warning(f"shopify {where}: custom app {app.client_id} is not set up for shop={shop!r}")
        return None, (jsonify({"error": "this app is not set up for this store"}), 403)
    return app, None


# ── Install steps ────────────────────────────────────────────────────────────
# Shared by the OAuth callback below and the embedded app's token exchange
# (routes/shopify_admin.py). Both end up with the same kind of token — an
# expiring offline token plus refresh token — and must provision the store the
# same way, so the steps live here once.

def token_payload_error(payload: dict, shop: str):
    """None if `payload` is a usable expiring offline token, else an error response."""
    if not payload.get("refresh_token") or not payload.get("expires_in"):
        # Shopify returned a non-expiring token after all. It will be refused
        # by the Admin API, so fail the install loudly here rather than let
        # every catalog fetch 403 afterwards with no hint why.
        logger.error(
            f"shopify install: expected an expiring token (refresh_token + "
            f"expires_in) but got keys={sorted(payload)} | shop={shop}"
        )
        return jsonify({"error": "shopify did not issue an expiring token"}), 502
    if not payload.get("access_token"):
        logger.error(f"shopify install: no access_token in response | shop={shop}")
        return jsonify({"error": "token exchange returned no token"}), 502
    return None


def store_token(shop: str, payload: dict) -> None:
    """Persist an expiring offline token (control-plane table, keyed by domain)."""
    granted_scope = payload.get("scope", "")
    expires_in = payload.get("expires_in")
    refresh_expires_in = payload.get("refresh_token_expires_in")

    logger.info(f"shopify install: token obtained | shop={shop} scope={granted_scope!r}")
    _app = app_for_shop(shop)
    _missing = missing_scopes(granted_scope, _app)
    if _missing:
        # Not fatal: the install still works for what WAS granted. But it means
        # the scope lists above and the app's toml have drifted apart again.
        logger.warning(
            f"shopify install: granted scope is missing {sorted(_missing)} | shop={shop} "
            f"requested={scopes_for(_app)!r} — check [access_scopes] in the app toml"
        )

    now = datetime.now(timezone.utc)
    token_row = db.session.get(ShopifyToken, shop)
    if token_row is None:
        token_row = ShopifyToken(store_domain=shop, refresh_count=0)
        db.session.add(token_row)
    token_row.access_token  = payload["access_token"]
    token_row.scope         = granted_scope
    token_row.fetched_at    = now
    token_row.expires_at    = now + timedelta(seconds=int(expires_in))
    token_row.refresh_token = payload["refresh_token"]
    token_row.refresh_token_expires_at = (
        now + timedelta(seconds=int(refresh_expires_in)) if refresh_expires_in else None
    )
    token_row.refresh_count = (token_row.refresh_count or 0) + 1
    token_row.last_error    = None
    db.session.commit()
    logger.info(
        f"shopify install: token stored | shop={shop} "
        f"access_expires_in={int(expires_in)}s refresh_expires_in={refresh_expires_in}"
    )


def provision_tenant(shop: str):
    """
    Create (or re-activate) the store's tenant and database, and start the
    catalog build. Call after store_token + record_install. Returns None, or an
    error response if the database could not be set up.
    """
    # ── Tenant row: one per shop domain ──────────────────────────────────────
    # Keyed on shopify_domain, not on a UUID the client supplies: the shop
    # domain is the only stable identifier Shopify gives us, and it is what
    # every webhook and proxied request arrives with. A re-install of the same
    # store must reuse its row and database, history included.
    tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    reinstall = tenant is not None

    if tenant is None:
        tenant_id = uuid_mod.uuid4()
        tenant = Tenant(
            tenant_id=tenant_id,
            license_id=_generate_shop_token(),
            db_name=_derive_db_name(str(tenant_id)),
            plan="free",
            status="active",
            features={},
            ecommerce_backend="shopify",
            shopify_domain=shop,
            site_domain=shop,
        )
        db.session.add(tenant)
        logger.info(f"shopify install: new tenant | shop={shop} tenant_id={tenant_id} db={tenant.db_name}")
    else:
        logger.info(
            f"shopify install: re-install | shop={shop} tenant_id={tenant.tenant_id} "
            f"current_status={tenant.status}"
        )
        if tenant.status == "archived":
            # Uninstall archives but keeps the database for the grace period,
            # so a re-install inside that window comes back with its history.
            tenant.archived_at = None
        tenant.ecommerce_backend = "shopify"
        tenant.status = "active"
        tenant.build_attempts = 0
        if not tenant.license_id:
            tenant.license_id = _generate_shop_token()

    db.session.commit()

    # ── Database + schema ────────────────────────────────────────────────────
    base_dsn = current_app.config["SQLALCHEMY_DATABASE_URI"]
    try:
        ensure_tenant_database(base_dsn, tenant.db_name)
        _create_tenant_schema(tenant.db_name, base_dsn)
        tenant.schema_migrated_at = datetime.now(timezone.utc)
    except (TenantDBProvisionError, Exception) as e:
        logger.error(f"shopify install: database setup failed | shop={shop} | {e}", exc_info=True)
        tenant.status = "provision_failed"
        tenant.last_build_error = str(e)
        db.session.commit()
        return jsonify({"error": f"database setup failed: {e}"}), 500

    tenant.status = "warming"
    db.session.commit()

    # Evict any loader already cached for this tenant. On a re-install the
    # registry still holds the loader built with the PREVIOUS token — degraded,
    # if that token stopped working — and the build thread's get_loader() is a
    # cache hit that returns it untouched: no fetch, no use of the token just
    # stored, straight to provision_failed. Evicting forces a real rebuild.
    if reinstall:
        from store_registry import get_tenant_registry
        registry = get_tenant_registry()
        if registry is not None:
            registry.evict(str(tenant.tenant_id))
            logger.info(f"shopify install: evicted cached loader | tenant_id={tenant.tenant_id}")

    logger.info(f"shopify install: starting catalog build | shop={shop} tenant_id={tenant.tenant_id}")
    _start_background_build(tenant.tenant_id, current_app._get_current_object())

    logger.info(
        f"shopify install: ✅ install complete | shop={shop} tenant_id={tenant.tenant_id} "
        f"reinstall={reinstall} api_version={SHOPIFY_API_VERSION}"
    )
    return None


@shopify_oauth_bp.route("/shopify/install", methods=["GET"], defaults={"client_id": None})
@shopify_oauth_bp.route("/shopify/install/<client_id>", methods=["GET"])
def shopify_install(client_id):
    """Start the OAuth flow. Point the app's application_url here
    (the public app: /shopify/install; a custom app: /shopify/install/<its client id>)."""
    shop = (request.args.get("shop") or "").strip().lower()

    if not _valid_shop(shop):
        logger.warning(f"shopify install: invalid shop parameter | shop={shop!r}")
        return jsonify({"error": "invalid shop parameter"}), 400

    app, error = _app_or_error(client_id, shop, "install")
    if error:
        return error

    # Shopify signs this request too, but only once the app is known to the
    # store. A first-time install arrives unsigned, so a missing hmac is not
    # an error here — the callback's hmac + state are what actually gate the
    # token exchange.
    if request.args.get("hmac") and not _verify_oauth_hmac(request.args, app.client_secret):
        logger.warning(f"shopify install: hmac present but invalid | shop={shop!r}")
        return jsonify({"error": "invalid signature"}), 401

    # A merchant opening an app that is already installed and working: go
    # straight to the app page instead of re-running the install.
    if (request.args.get("hmac") and _fresh_admin_open(request.args)
            and _install_is_healthy(shop, app)):
        logger.info(f"shopify install: already installed, opening app page | shop={shop}")
        return _app_page_redirect(shop)

    if not SHOPIFY_APP_BASE_URL:
        logger.warning(
            "shopify install: SHOPIFY_APP_BASE_URL is not set — deriving redirect_uri "
            f"from the request ({request.url_root!r}). Shopify will reject it unless it "
            "matches redirect_urls in the app toml exactly."
        )
    redirect_uri = _app_url(callback_path(app))
    authorize_url = (
        f"https://{shop}/admin/oauth/authorize?"
        + urllib.parse.urlencode({
            "client_id":    app.client_id,
            "scope":        scopes_for(app),
            "redirect_uri": redirect_uri,
            "state":        _make_state(shop, app.client_secret),
        })
    )
    logger.info(
        f"shopify install: redirecting to consent screen | shop={shop} "
        f"app={'custom ' + app.client_id if app.custom else 'public'} redirect_uri={redirect_uri}"
    )
    return redirect(authorize_url, code=302)


@shopify_oauth_bp.route("/shopify/auth/callback", methods=["GET"], defaults={"client_id": None})
@shopify_oauth_bp.route("/shopify/auth/callback/<client_id>", methods=["GET"])
def shopify_auth_callback(client_id):
    shop  = (request.args.get("shop") or "").strip().lower()
    code  = (request.args.get("code") or "").strip()
    state = (request.args.get("state") or "").strip()

    logger.info(f"shopify callback: received | shop={shop!r} code={'present' if code else 'MISSING'}")

    if not _valid_shop(shop):
        logger.warning(f"shopify callback: invalid shop | shop={shop!r}")
        return jsonify({"error": "invalid shop parameter"}), 400
    if not code:
        return jsonify({"error": "missing code"}), 400
    app, error = _app_or_error(client_id, shop, "callback")
    if error:
        return error
    if not _verify_oauth_hmac(request.args, app.client_secret):
        logger.warning(f"shopify callback: hmac verification failed | shop={shop}")
        return jsonify({"error": "invalid signature"}), 401
    # A staff member linking a WhatsApp number as store admin (channel_admin.py):
    # a per-user sign-in, not an install. Nothing below runs for it.
    import channel_admin
    if channel_admin.is_admin_state(state):
        from routes.channel_admin import shopify_callback
        return shopify_callback(shop, code, state, app)
    if not _valid_state(state, shop, app.client_secret):
        # Either a replayed/forged callback, or a merchant who left the consent
        # screen open for more than 10 minutes. Both get sent back to the start.
        logger.warning(f"shopify callback: state invalid or expired | shop={shop}")
        return redirect(_app_url(f"{install_path(app)}?shop={urllib.parse.quote(shop)}"), code=302)

    # ── Exchange the code for an EXPIRING offline Admin API token ────────────
    # expiring=1 is required. Without it Shopify issues a non-expiring offline
    # token, which the Admin API now rejects outright with 403 "Non-expiring
    # access tokens are no longer accepted" — the install appears to succeed
    # and every catalog fetch after it fails.
    try:
        resp = http_requests.post(
            f"https://{shop}/admin/oauth/access_token",
            data={
                "client_id":     app.client_id,
                "client_secret": app.client_secret,
                "code":          code,
                "expiring":      "1",
            },
            timeout=20,
        )
        if resp.status_code >= 400:
            logger.error(
                f"shopify callback: token exchange refused | shop={shop} "
                f"HTTP {resp.status_code} | body={resp.text[:500]!r}"
            )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as e:
        logger.error(f"shopify callback: token exchange failed | shop={shop} | {e}", exc_info=True)
        return jsonify({"error": "token exchange failed"}), 502

    error = token_payload_error(payload, shop)
    if error:
        return error
    store_token(shop, payload)

    # ── Which app this store now runs on ─────────────────────────────────────
    # From here on, its App Proxy signatures, webhook HMACs and token refreshes
    # are checked with THIS app's secret (shopify_apps.app_for_shop). Only a
    # verified callback like this one can set it.
    record_install(shop, app)

    error = provision_tenant(shop)
    if error:
        return error
    return _app_page_redirect(shop)


@shopify_oauth_bp.route("/installed", methods=["GET"])
def installed():
    """
    The app page: where a merchant lands after installing, and every time
    they open the app from Shopify admin (via /shopify/install). This app is
    not embedded, so this backend-rendered page is its only admin UI.

    Store-specific controls (Instagram) appear only with a valid owner token
    `t` (merchant_session.py). Without one, e.g. a bookmarked or shared link,
    the page shows the general setup steps only.
    """
    shop = (request.args.get("shop") or "").strip().lower()
    if _valid_shop(shop):
        # A store on the embedded app has its page inside the Shopify admin;
        # showing this standalone one too is an App Store rejection
        # ("switches between embedded and not embedded versions").
        app = app_for_shop(shop)
        if is_embedded(app):
            return redirect(admin_app_url(shop, app), code=302)
    is_owner = _valid_shop(shop) and merchant_session.verify(request.args.get("t") or "", shop)
    tenant = Tenant.query.filter_by(shopify_domain=shop).first() if _valid_shop(shop) else None
    catalog_note = (
        "<p>MiraQ is running on your store.</p>"
        if tenant is not None and tenant.status == "active" else
        "<p>Your catalog is being indexed now. This usually takes a few minutes for "
        "a small store, longer for a large one.</p>"
    )
    if is_owner:
        instagram_html = instagram_section_html(shop)
    elif _valid_shop(shop) and instagram_offered(shop):
        instagram_html = (
            "<h2>Instagram</h2><p>To connect Instagram, open <strong>MiraQ</strong> "
            "from your Shopify admin (<strong>Apps</strong>).</p>"
        )
    else:
        instagram_html = ""
    # App Store 5.1.3: detailed embed setup, ideally a deep link. This one
    # opens the live theme's editor with the MiraQ app embed ALREADY switched
    # on (context=apps&activateAppId=<client_id>/<embed block handle>); the
    # merchant only reviews and clicks Save. The handle is the block's file
    # name: extensions/miraq-commerce-agent/blocks/miraq_widget.liquid.
    # The embed belongs to whichever app this store installed (public or custom).
    app_client_id = app_for_shop(shop).client_id if _valid_shop(shop) else ""
    embed_link = (
        f"https://{shop}/admin/themes/current/editor?context=apps"
        f"&activateAppId={app_client_id}/{_EMBED_BLOCK_HANDLE}"
        if _valid_shop(shop) and app_client_id else ""
    )
    button = (
        f"<p><a class='btn' href='{html.escape(embed_link)}' target='_top'>"
        "Turn on the MiraQ widget</a></p>" if embed_link else ""
    )

    return (
        "<!doctype html><meta charset='utf-8'>"
        "<title>MiraQ Commerce Agent</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;"
        "padding:0 1rem;line-height:1.6;color:#1a1a1a}"
        ".btn{display:inline-block;background:#1a1a1a;color:#fff;padding:.6rem 1.1rem;"
        "border-radius:8px;text-decoration:none;border:0;font:inherit;cursor:pointer}"
        ".btn.secondary{background:#fff;color:#1a1a1a;border:1px solid #c9c9c9}"
        "li{margin:.3rem 0}</style>"
        "<h1>MiraQ is installed</h1>"
        + catalog_note +
        "<h2>Finish setup: turn on the chat widget</h2>"
        "<ol>"
        "<li>Click <strong>Turn on the MiraQ widget</strong> below. Your theme editor "
        "opens with the MiraQ app embed already switched on.</li>"
        "<li>Check the widget in the preview, then click <strong>Save</strong>.</li>"
        "<li>Open your store and look for the chat button in the corner.</li>"
        "</ol>"
        + button +
        "<p>To turn it off later: theme editor → <strong>App embeds</strong> → "
        "switch off <strong>MiraQ Shopper Agent</strong> → Save.</p>"
        + instagram_html
    ), 200