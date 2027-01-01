"""
routes/whatsapp_connect.py — the store's WhatsApp connection, as its admin
shows it: the Shopify app (routes/shopify_admin.py) and the WordPress
plugin's WhatsApp tab (routes/webhook_routes.py).

The signup and the token belong to the WhatsApp webhook service
(channel_service.py). MiraQ checks who is asking, gets the signup link from
the service, and shows the number the service then reports with
POST /channel-connections.

WHO IS OFFERED IT
  Every WordPress store and custom Shopify app; the public Shopify app only
  with INSTAGRAM_PUBLIC_APP=1 in .env (one switch for both channels).
  tenants.features["whatsapp_connect"] = false hides it for one store, like
  instagram_connect.
"""

import channel_service
from models import db
from routes import instagram_connect
from shopify_apps import app_for_shop

_CHANNEL = "whatsapp"

# The switches the admins show for WhatsApp: only "Reply only to messages
# with text" for now (Instagram also has ai_replies).
EDITABLE_SETTINGS = ("text_only",)


def is_offered(tenant) -> bool:
    if (tenant is None or tenant.status == "archived" or channel_service.opted_out(tenant, _CHANNEL)
            or not channel_service.is_configured(_CHANNEL)):
        return False
    if not channel_service.is_shopify(tenant):
        return True
    return instagram_connect.INSTAGRAM_PUBLIC_APP or bool(app_for_shop(tenant.shopify_domain).custom)


def status(tenant) -> dict:
    """What the admin shows. The page asks for a signup link separately, when
    the merchant clicks Connect (start())."""
    if not is_offered(tenant):
        return {"available": False}
    out = {"available": True, "connected": False, "number": None, "name": None,
           "needs_reconnect": False, "settings": None}
    row = channel_service.current(tenant, _CHANNEL)
    if row is not None and row.is_active:
        out.update({
            "connected": True,
            "number": row.phone_display or row.display_name or row.external_account_id,
            "name": row.display_name if row.phone_display else None,
            "needs_reconnect": row.needs_reconnect,
            "settings": {k: v for k, v in row.get_settings().items() if k in EDITABLE_SETTINGS},
        })
    return out


def start(tenant) -> str:
    """The link that starts the WhatsApp signup, or "" if there is none right now."""
    return channel_service.start_connect(tenant, _CHANNEL)


def update_settings(tenant, changes: dict) -> bool:
    """Save the WhatsApp switches ({text_only}); other keys are ignored.
    False when the store has no WhatsApp number. Commits."""
    row = channel_service.current(tenant, _CHANNEL) if tenant is not None else None
    if row is None:
        return False
    row.update_settings({k: v for k, v in (changes or {}).items() if k in EDITABLE_SETTINGS})
    db.session.commit()
    return True


def disconnect(tenant) -> bool:
    """The merchant's Disconnect button. False if it didn't work; still connected then."""
    return channel_service.disconnect_store(tenant, _CHANNEL)
