"""
routes/instagram_connect.py — the store's Instagram connection, as its admin
shows it: the Shopify app (routes/shopify_admin.py) and the WordPress plugin's
Instagram tab (routes/webhook_routes.py).

The login and the token belong to the Instagram webhook service
(channel_service.py). MiraQ checks who is asking, gets the login link from the
service, and shows the connection the service then reports with
POST /channel-connections.

WHO IS OFFERED IT
  Every WordPress store and custom Shopify app; the public Shopify app only
  with INSTAGRAM_PUBLIC_APP=1 in .env. One store can be opted out with
  tenants.features["instagram_connect"] = false (set by hand, no deploy):
      UPDATE tenants SET features = features || '{"instagram_connect": false}'
      WHERE shopify_domain = '<store>.myshopify.com';
  Remove the key (features - 'instagram_connect') to offer it again. This only
  hides connecting; an account already connected keeps working.
"""

import os

import channel_service
from models import db
from shopify_apps import app_for_shop

_CHANNEL = "instagram"

# Instagram in the public (App Store) app. Off unless set. The public app's
# admin page must first use POST /shopify/admin/instagram/start.
INSTAGRAM_PUBLIC_APP = os.getenv("INSTAGRAM_PUBLIC_APP", "").strip().lower() in ("1", "true", "yes", "on")


def is_offered(tenant) -> bool:
    if (tenant is None or tenant.status == "archived" or channel_service.opted_out(tenant, _CHANNEL)
            or not channel_service.is_configured(_CHANNEL)):
        return False
    if not channel_service.is_shopify(tenant):
        return True
    return INSTAGRAM_PUBLIC_APP or bool(app_for_shop(tenant.shopify_domain).custom)


def status(tenant) -> dict:
    """What the admin shows. The page asks for a login link separately, when
    the merchant clicks Connect (start())."""
    if not is_offered(tenant):
        return {"available": False}
    row = channel_service.current(tenant, _CHANNEL)
    if row is None or not row.is_active:
        return {"available": True, "connected": False, "account": None}
    return {
        "available": True,
        "connected": True,
        "account": row.display_name or row.external_account_id,
        "page_name": None,   # was the Facebook Page; kept for the plugin and page that read it
        "connected_by": row.connected_by,
        "needs_reconnect": row.needs_reconnect,
        "settings": row.get_settings(),
    }


def start(tenant) -> str:
    """The link that starts the Instagram login, or "" if there is none right now."""
    return channel_service.start_connect(tenant, _CHANNEL)


def update_settings(tenant, changes: dict) -> bool:
    """Save the Instagram switches ({ai_replies, text_only}). False if not connected."""
    row = channel_service.current(tenant, _CHANNEL)
    if row is None:
        return False
    row.update_settings(changes or {})
    db.session.commit()
    return True


def disconnect(tenant) -> bool:
    """The merchant's Disconnect button. False if it didn't work; still connected then."""
    return channel_service.disconnect_store(tenant, _CHANNEL)
