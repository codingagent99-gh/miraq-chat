"""
channel_link.py — one-time customer sign-in for channel users (Instagram,
WhatsApp) on Shopify and WooCommerce stores.

A channel only tells us the sender's channel ID, never an email, so a guest
who asks for their orders proves who they are ONCE with the store's own
customer login. MiraQ then remembers channel user → store customer in that
store's database (models/channel_link.py).

Flow (Shopify)
  1. Guest asks for orders → create_link_request() → Sign in button with
     {base}/channel-link/start?s=<state>
  2. /channel-link/start  shows "You're linking this chat to <store>" and a
     Continue button to Shopify's authorize endpoint (PKCE, S256).
  3. Shopify → /channel-link/shopify/callback?code&state
     complete_sign_in(): token exchange (public client, no secret), then
     Customer Account API `customer { id emailAddress }`.
  4. save_link() stores the customer ID (no Shopify token is kept); the
     customer's next message starts with "Signed in as r***@…. Not you?
     Reply Sign out."

Flow (WooCommerce, plugin 1.0.17+)
  The backend can't read a WooCommerce shopper's orders by itself: the
  plugin returns them only for a token its own site key signed. So the
  plugin hands MiraQ one, for that shopper only, when they link the chat.
  1. As above; offered only when sign_in_available() (the plugin reported
     support: POST /webhooks/woocommerce/<licence>/channel-sign-in).
  2. /channel-link/start's Continue goes to the store's own site:
     <wp_base_url>/?miraq_channel_link=<state>. The plugin sends a logged-out
     shopper through My Account login, then asks "Link this chat to your
     account?".
  3. On Link, the plugin saves a link ID on the user, signs a chat token
     (identity.verify_channel_token: aud "channel", 90 days) and posts
     {state, token} to POST /webhooks/woocommerce/<licence>/channel-link,
     signed with the site key. That route consumes the state, checks the
     token and saves the link with the token (encrypted).
  4. The plugin redirects to /channel-link/done?s=<state>: "You're signed in".
  The token travels on the customer's order calls (identity.py →
  woo_client). "Sign out" deletes the link and asks the plugin to drop the
  link ID (revoke_on_store()), after which the plugin refuses the token. A
  token the plugin refuses (user deleted, site key changed) removes the link.

Shopify specifics (Customer Account API docs):
  - Endpoints are discovered from the storefront domain:
    /.well-known/openid-configuration and /.well-known/customer-account-api.
  - An app authenticating with its own client ID (the app config's
    [customer_authentication] redirect_uris) is a PUBLIC client: PKCE, no
    client secret, no refresh token. Fine here — we only need the identity once.
  - The authorize endpoint can't load in an iframe; the Continue button is a
    normal top-level link, which is what Instagram's in-app browser opens.

The state value is "<tenant id hex>.<random>": the tenant part lets the
callback find the right store database; the random part (stored hashed,
single use, 10 minutes) is what authenticates it.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import requests as http_requests
from flask import request
from sqlalchemy.exc import IntegrityError

from chat_logger import get_logger

logger = get_logger("miraq_chat")

CHANNEL_LINK_TTL_DAYS = int(os.getenv("CHANNEL_LINK_TTL_DAYS", "90"))
LINK_REQUEST_MINUTES = 10
# Shopify requires this exact scope string for customer sign-in.
CUSTOMER_SCOPE = "openid email customer-account-api:full"
CALLBACK_PATH = "/channel-link/shopify/callback"
START_PATH = "/channel-link/start"
DONE_PATH = "/channel-link/done"
# WooCommerce: the query variable the plugin's sign-in page answers on.
WP_QUERY_VAR = "miraq_channel_link"
# How long after signing in the "You're signed in" page still shows.
DONE_PAGE_MINUTES = 30


# The public App Store app reads only the customer ID from the Customer
# Account API, so it needs no access to customers' names, emails, phones or
# addresses (protected customer data level 2). The custom app also reads the
# email, masked to r***@… in the "Signed in as" notice; on the public app
# that notice says "your account" instead.
def _reads_email(shop_domain: str) -> bool:
    from shopify_apps import app_for_shop
    return bool(app_for_shop(shop_domain).custom)


# Messages that sign the customer out of this chat (compared lower-cased, trimmed).
UNLINK_COMMANDS = frozenset({"unlink", "log out", "logout", "sign out", "signout"})

_HTTP_TIMEOUT = 10
_DISCOVERY_TTL_S = 3600


class ChannelLinkError(Exception):
    """A sign-in step failed; `user_message` is safe to show the customer."""

    def __init__(self, user_message: str, detail: str = ""):
        super().__init__(detail or user_message)
        self.user_message = user_message


def _utcnow():
    return datetime.now(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def public_base_url() -> str:
    from routes.shopify_oauth import SHOPIFY_APP_BASE_URL
    return SHOPIFY_APP_BASE_URL or request.url_root.rstrip("/")


def callback_url() -> str:
    return public_base_url() + CALLBACK_PATH


def mask_email(email: str) -> str:
    local, sep, domain = (email or "").partition("@")
    if not sep:
        return ""
    return f"{local[:1]}***@{domain}"


# ── Tables in existing store databases ───────────────────────────────────────

_ensured: set = set()
_ensure_lock = threading.Lock()


def ensure_tables(tenant) -> None:
    """Create the two link tables in this store's database if missing.

    New stores get them at provisioning (routes/provisioning._per_tenant_tables);
    stores provisioned earlier get them here, on first use, once per process.
    """
    if not tenant or not tenant.db_name or tenant.db_name in _ensured:
        return
    from models import db
    from models.channel_link import ChannelLink, ChannelLinkRequest
    from store_registry import get_engine_registry
    with _ensure_lock:
        if tenant.db_name in _ensured:
            return
        engine = get_engine_registry().get_engine(tenant.db_name)
        db.metadata.create_all(bind=engine, tables=[ChannelLink.__table__, ChannelLinkRequest.__table__],
                               checkfirst=True)
        _add_missing_columns(engine)
        _ensured.add(tenant.db_name)


# Columns added to channel_links after its first release.
_ADDED_COLUMNS = (("link_token_encrypted", "TEXT"),)


def _add_missing_columns(engine) -> None:
    from sqlalchemy import inspect, text
    have = {c["name"] for c in inspect(engine).get_columns("channel_links")}
    missing = [(name, ddl) for name, ddl in _ADDED_COLUMNS if name not in have]
    if not missing:
        return
    with engine.begin() as conn:
        for name, ddl in missing:
            conn.execute(text(f"ALTER TABLE channel_links ADD COLUMN {name} {ddl}"))
    logger.info(f"channel_link: added columns {[n for n, _ in missing]} to channel_links")


# ── Which stores can offer sign-in ───────────────────────────────────────────

def _wp_base(tenant) -> str:
    return str(getattr(tenant, "wp_base_url", "") or "").strip().rstrip("/")


def sign_in_available(tenant) -> bool:
    """
    Shopify stores on a custom app. Not on the public App Store app: sign-in
    needs customer_read_customers, which that app doesn't request; its chats
    say orders aren't available there. WooCommerce stores once their plugin reported that
    it handles the sign-in page (tenants.features["channel_sign_in"], set by
    POST /webhooks/woocommerce/<licence>/channel-sign-in), with a site URL
    and site key on record. An older plugin would just show its home page.
    """
    if tenant is None:
        return False
    backend = (tenant.ecommerce_backend or "woocommerce")
    if backend == "shopify":
        from shopify_apps import app_for_shop
        return bool(app_for_shop(tenant.shopify_domain).custom)
    if backend != "woocommerce":
        return False
    import site_key
    return (bool((tenant.features or {}).get("channel_sign_in"))
            and bool(_wp_base(tenant))
            and bool(site_key.public_key_b64(tenant)))


def store_sign_in_url(tenant, state: str, channel: str) -> str:
    """WooCommerce: the plugin's sign-in page on the store's own site."""
    from urllib.parse import urlencode
    return f"{_wp_base(tenant)}/?" + urlencode({WP_QUERY_VAR: state, "channel": channel})


def revoke_on_store(tenant, token: str) -> None:
    """
    WooCommerce, best effort, in the background: ask the plugin to drop the
    link ID in this chat token (DELETE miraq/v1/channel-link with the token),
    so it stops working at once instead of at expiry. Never raises.
    """
    base = _wp_base(tenant)
    if not token or not base:
        return
    from http_profiles import HttpProfileState, send
    from url_guard import GuardedSession
    try:
        state = HttpProfileState.from_tenant(tenant)
    except Exception:
        state = HttpProfileState()
    tenant_id = str(tenant.tenant_id)

    def _run():
        try:
            resp = send(GuardedSession(), "DELETE", f"{base}/wp-json/miraq/v1/channel-link",
                        state=state, headers={"X-MiraQ-Identity": token}, timeout=10)
            logger.info(f"channel_link: store asked to sign the link out | tenant={tenant_id} | "
                        f"status={resp.status_code}")
        except Exception as e:
            logger.warning(f"channel_link: store sign-out call failed | tenant={tenant_id} | "
                           f"{type(e).__name__}: {e}")

    threading.Thread(target=_run, name="channel-link-revoke", daemon=True).start()


# ── Links ────────────────────────────────────────────────────────────────────

def find_link(channel: str, channel_user_id: str):
    """The valid link for this channel user in the bound store, or None."""
    from models.channel_link import ChannelLink
    link = (ChannelLink.query.filter_by(channel=channel, channel_user_id=channel_user_id)
            .order_by(ChannelLink.linked_at.desc()).first())
    return link if link is not None and link.is_valid() else None


def save_link(channel: str, channel_user_id: str, customer_id: str, email: str,
              link_token: str = "", expires_at=None):
    """Create or replace this channel user's link (one per user per store).

    link_token / expires_at: WooCommerce only — the plugin's chat token and
    its expiry (the link never outlives the token).
    """
    from models import db
    from models.channel_link import ChannelLink
    from tenant_crypto import encrypt_secret
    now = _utcnow()
    # channel_user_id is encrypted when ENCRYPT_CUSTOMER_DATA=1; filter_by matches
    # the row in either form, so an existing link is updated, never duplicated.
    link = (ChannelLink.query.filter_by(channel=channel, channel_user_id=channel_user_id)
            .order_by(ChannelLink.linked_at.desc()).first())
    replaced = link is not None and link.customer_id != customer_id
    if link is None:
        link = ChannelLink(channel=channel, channel_user_id=channel_user_id)
        db.session.add(link)
    link.customer_id = customer_id
    link.email_display = mask_email(email)
    link.linked_at = now
    link.expires_at = now + timedelta(days=CHANNEL_LINK_TTL_DAYS)
    if expires_at is not None and expires_at < link.expires_at:
        link.expires_at = expires_at
    link.link_token_encrypted = encrypt_secret(link_token) if link_token else None
    link.notice_pending = True
    try:
        db.session.commit()
    except IntegrityError:
        # A parallel callback for the same user won the insert; update that row.
        db.session.rollback()
        return save_link(channel, channel_user_id, customer_id, email, link_token, expires_at)
    logger.info(
        f"channel_link: linked | {channel} user → customer {customer_id}"
        + (" (replaced a different customer)" if replaced else "")
    )
    return link


def unlink(channel: str, channel_user_id: str, tenant=None) -> bool:
    """Delete this channel user's link. With `tenant`, a WooCommerce link's
    chat token is also signed out on the store (revoke_on_store)."""
    from models import db
    from models.channel_link import ChannelLink
    query = ChannelLink.query.filter_by(channel=channel, channel_user_id=channel_user_id)
    tokens = [row.link_token for row in query.all()] if tenant is not None else []
    n = query.delete(synchronize_session=False)
    db.session.commit()
    if n:
        logger.info(f"channel_link: unlinked | {channel} user")
    for token in tokens:
        if token:
            revoke_on_store(tenant, token)
    return bool(n)


# ── Link requests ────────────────────────────────────────────────────────────

def create_link_request(tenant, channel: str, channel_user_id: str, conversation_id) -> str:
    """Store a pending sign-in and return the Sign in URL for the button."""
    from models import db
    from models.channel_link import ChannelLinkRequest
    from tenant_crypto import encrypt_secret

    state = f"{uuid.UUID(str(tenant.tenant_id)).hex}.{secrets.token_urlsafe(32)}"
    verifier = secrets.token_urlsafe(48)  # 64 chars, within PKCE's 43–128
    db.session.add(ChannelLinkRequest(
        state_hash=_hash(state),
        channel=channel,
        channel_user_id=channel_user_id,
        conversation_id=conversation_id,
        code_verifier_encrypted=encrypt_secret(verifier),
        expires_at=_utcnow() + timedelta(minutes=LINK_REQUEST_MINUTES),
    ))
    db.session.commit()
    return f"{public_base_url()}{START_PATH}?s={state}"


def tenant_from_state(state: str):
    """The store named in the state's first part (not proof of anything by itself)."""
    from models import Tenant
    head, sep, _rest = (state or "").partition(".")
    if not sep:
        return None
    try:
        return Tenant.query.get(uuid.UUID(hex=head))
    except (ValueError, AttributeError):
        return None


def pending_request(state: str):
    """The unused, unexpired request for this state in the bound store, or None."""
    from models.channel_link import ChannelLinkRequest
    row = ChannelLinkRequest.query.filter_by(state_hash=_hash(state)).first()
    if row is None or row.used_at is not None:
        return None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    return row if expires > _utcnow() else None


def used_request(state: str):
    """The request for this state if it was used in the last DONE_PAGE_MINUTES
    (for the "You're signed in" page), else None."""
    from models.channel_link import ChannelLinkRequest
    row = ChannelLinkRequest.query.filter_by(state_hash=_hash(state)).first()
    if row is None or row.used_at is None:
        return None
    used = row.used_at if row.used_at.tzinfo else row.used_at.replace(tzinfo=timezone.utc)
    return row if used > _utcnow() - timedelta(minutes=DONE_PAGE_MINUTES) else None


def consume_request(state: str):
    """Mark the request used — atomically, so a replayed callback gets nothing."""
    from models import db
    from models.channel_link import ChannelLinkRequest
    now = _utcnow()
    n = (ChannelLinkRequest.query
         .filter(ChannelLinkRequest.state_hash == _hash(state),
                 ChannelLinkRequest.used_at.is_(None),
                 ChannelLinkRequest.expires_at > now)
         .update({ChannelLinkRequest.used_at: now}, synchronize_session=False))
    db.session.commit()
    if n != 1:
        return None
    return ChannelLinkRequest.query.filter_by(state_hash=_hash(state)).first()


# ── Shopify customer login ───────────────────────────────────────────────────

_discovery_cache: dict = {}


def _discover(shop_domain: str, path: str) -> dict:
    key = (shop_domain, path)
    hit = _discovery_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        resp = http_requests.get(f"https://{shop_domain}{path}", timeout=_HTTP_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        raise ChannelLinkError("We couldn't reach the store's sign-in right now. Please try again.",
                               f"discovery {path} failed for {shop_domain}: {e}")
    _discovery_cache[key] = (time.monotonic() + _DISCOVERY_TTL_S, data)
    return data


# The OpenID issuer of a Shopify store's customer login carries the store's
# numeric ID ("https://shopify.com/authentication/<shop id>"), the same ID its
# customer account pages live under (shopify.com/<shop id>/account/orders/...).
_SHOPIFY_ISSUER_RE = re.compile(r"^https://shopify\.com/authentication/(\d+)/?$")


def account_orders_base(shop_domain: str) -> str:
    """
    "https://shopify.com/<shop id>/account/orders/" for this store — append an
    order's numeric ID to open it in the customer's account — or "" when it
    can't be worked out. Uses the discovery document the sign-in already
    fetches (cached for an hour), so no extra Shopify permission is needed.
    """
    if not shop_domain:
        return ""
    try:
        config = _discover(shop_domain, "/.well-known/openid-configuration")
        issuer = str((config or {}).get("issuer") or "").strip()
    except Exception as e:
        logger.warning(f"channel_link: account orders URL unavailable | {shop_domain} | {e}")
        return ""
    match = _SHOPIFY_ISSUER_RE.match(issuer)
    if not match:
        logger.warning(f"channel_link: unexpected OpenID issuer | {shop_domain} | {issuer!r}")
        return ""
    return f"https://shopify.com/{match.group(1)}/account/orders/"


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")  # no padding


def authorize_url(tenant, state: str, request_row) -> str:
    from urllib.parse import urlencode
    from shopify_apps import app_for_shop
    from tenant_crypto import decrypt_secret
    # The login client is the app this store installed (public or custom).
    client_id = app_for_shop(tenant.shopify_domain).client_id
    config = _discover(tenant.shopify_domain, "/.well-known/openid-configuration")
    endpoint = config.get("authorization_endpoint")
    if not endpoint or not client_id:
        raise ChannelLinkError("Sign-in isn't available for this store right now.",
                               "no authorization_endpoint or app client id")
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": callback_url(),
        "scope": CUSTOMER_SCOPE,
        "state": state,
        "code_challenge": _code_challenge(decrypt_secret(request_row.code_verifier_encrypted)),
        "code_challenge_method": "S256",
    }
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"


def complete_sign_in(tenant, request_row, code: str) -> Tuple[str, str]:
    """Exchange the code and read the signed-in customer. Returns (customer_id, email).

    email is always "" on the public app, which reads only the ID.
    """
    from shopify_apps import app_for_shop
    from tenant_crypto import decrypt_secret
    client_id = app_for_shop(tenant.shopify_domain).client_id

    config = _discover(tenant.shopify_domain, "/.well-known/openid-configuration")
    try:
        token_resp = http_requests.post(config["token_endpoint"], data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "redirect_uri": callback_url(),
            "code": code,
            "code_verifier": decrypt_secret(request_row.code_verifier_encrypted),
        }, timeout=_HTTP_TIMEOUT)
        token_resp.raise_for_status()
        access_token = token_resp.json()["access_token"]
    except Exception as e:
        raise ChannelLinkError("Sign-in didn't complete. Please go back to the chat and try again.",
                               f"token exchange failed: {e}")

    api = _discover(tenant.shopify_domain, "/.well-known/customer-account-api")
    try:
        resp = http_requests.post(
            api["graphql_api"],
            json={"query": ("query { customer { id emailAddress { emailAddress } } }"
                            if _reads_email(tenant.shopify_domain)
                            else "query { customer { id } }")},
            headers={"Content-Type": "application/json", "Authorization": access_token},
            timeout=_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        customer = ((resp.json() or {}).get("data") or {}).get("customer") or {}
    except Exception as e:
        raise ChannelLinkError("We couldn't read your account. Please try again.",
                               f"customer query failed: {e}")
    # The token is deliberately not kept: the link needs only the verified ID.
    gid = str(customer.get("id") or "")
    customer_id = gid.rsplit("/", 1)[-1]
    if not customer_id.isdigit():
        raise ChannelLinkError("We couldn't read your account. Please try again.",
                               f"unexpected customer id {gid!r}")
    email = ((customer.get("emailAddress") or {}).get("emailAddress")) or ""
    return customer_id, email