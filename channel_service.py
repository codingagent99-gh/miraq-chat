"""
channel_service.py — calls from MiraQ to the Instagram and WhatsApp webhook
services.

The webhook services own everything to do with Meta: the login, the tokens,
subscribing accounts, receiving messages and sending replies. MiraQ keeps only
which store an account belongs to (models/channel_connection.py) and the
store's switches.

Each channel has its own service URL. Both can point at the same service.

    INSTAGRAM_WEBHOOK_URL, WHATSAPP_WEBHOOK_URL    base URLs (.env)

Every call is a JSON POST with the header X-MiraQ-Channel-Key: <CHANNEL_API_KEY>.

  POST {base}/internal/licenses/sync
      {"licenses": [{"license_id", "is_active": true}]}
      -> 200 {"success": true}
      Sent for the one store just before connect/start: the service refuses to
      save a connection for a licence it doesn't know.

  POST {base}/internal/connect/start
      {"channel", "license_id", "return_url"}
      -> 200 {"connect_url"}
      The page that starts the merchant's login, opened in a pop-up. MiraQ asks
      for one only after checking the request comes from the store's admin, so
      the link must be hard to guess, short-lived and work for this store only.
      return_url is the store's MiraQ page, for a "Back to MiraQ" button.

  POST {base}/internal/disconnect
      {"channel", "license_id", "external_account_id"}
      -> 200 {"disconnected": true}
      Unsubscribe the account at Meta and delete its token. Also true when the
      service has nothing for this account. Called when the merchant
      disconnects, and when the store uninstalls MiraQ. The service must not
      call DELETE /channel-connections in answer: MiraQ removes its own row.

  POST {base}/internal/send-message
      Messages MiraQ starts itself: whatsapp_push.py, routes/channel_link.py.

And the other way, service to MiraQ (routes/channel.py):
  POST /channel-connections                 after a login: links the account
  POST /channel-connections/token-invalid   a token stopped working
  POST /chat/channel                        a customer's message
"""

import os

import requests

from chat_logger import get_logger
from models import db, ChannelConnection

logger = get_logger("miraq_chat")

_URL_ENV = {"instagram": "INSTAGRAM_WEBHOOK_URL", "whatsapp": "WHATSAPP_WEBHOOK_URL"}
_TIMEOUT_S = 20


def _base_url(channel: str) -> str:
    return os.getenv(_URL_ENV[channel], "").strip().rstrip("/")


def _channel_key() -> str:
    from app_config import CHANNEL_API_KEY
    return CHANNEL_API_KEY


def is_configured(channel: str) -> bool:
    """The channel's webhook service is set up, so connecting can be offered."""
    return bool(_base_url(channel) and _channel_key())


def _post(channel: str, path: str, body: dict):
    """The service's JSON answer to a 200, else None. Never raises. Answers are
    not logged: a connect link lets whoever holds it connect an account."""
    if not is_configured(channel):
        logger.error(f"channel service: {_URL_ENV[channel]} or CHANNEL_API_KEY not set | {path}")
        return None
    try:
        resp = requests.post(f"{_base_url(channel)}{path}", json=body,
                             headers={"X-MiraQ-Channel-Key": _channel_key()}, timeout=_TIMEOUT_S)
        if resp.status_code != 200:
            logger.error(f"channel service: {channel} {path} -> HTTP {resp.status_code}")
            return None
        data = resp.json()
    except Exception as e:
        logger.error(f"channel service: {channel} {path} failed | {e}")
        return None
    return data if isinstance(data, dict) else None


# ── connect ──────────────────────────────────────────────────────────────────

def start_connect(tenant, channel: str) -> str:
    """The link that starts the merchant's login, or "" when the service didn't
    give one. Only call it for a request proven to come from the store's admin."""
    synced = _post(channel, "/internal/licenses/sync", {
        "licenses": [{"license_id": tenant.license_id, "is_active": True}],
    })
    if (synced or {}).get("success") is not True:
        logger.error(f"channel service: licence not synced | {channel} tenant={tenant.tenant_id}")
        return ""
    data = _post(channel, "/internal/connect/start", {
        "channel": channel,
        "license_id": tenant.license_id,
        "return_url": _admin_url(tenant, channel),
    })
    url = str((data or {}).get("connect_url") or "").strip()
    if not url.startswith(("https://", "http://")):
        logger.error(f"channel service: no connect link | {channel} tenant={tenant.tenant_id}")
        return ""
    logger.info(f"channel service: connect link issued | {channel} tenant={tenant.tenant_id}")
    return url


def _admin_url(tenant, channel: str) -> str:
    """The store's MiraQ page: inside the Shopify admin, or the plugin's
    Instagram / WhatsApp tab. "" when the WordPress site isn't known."""
    if is_shopify(tenant):
        from shopify_apps import admin_app_url, app_for_shop
        return admin_app_url(tenant.shopify_domain, app_for_shop(tenant.shopify_domain))
    base = str(tenant.wp_base_url or "").strip().rstrip("/")
    if not base and tenant.site_domain:
        base = f"https://{str(tenant.site_domain).strip().strip('/')}"
    return f"{base}/wp-admin/admin.php?page=miraq-settings&tab={channel}" if base else ""


# ── disconnect ───────────────────────────────────────────────────────────────

def disconnect_account(tenant, row) -> bool:
    """Ask the service to unsubscribe this account and delete its token."""
    data = _post(row.channel, "/internal/disconnect", {
        "channel": row.channel,
        "license_id": tenant.license_id,
        "external_account_id": row.external_account_id,
    })
    done = (data or {}).get("disconnected") is True
    if not done:
        logger.error(f"channel service: not disconnected | tenant={tenant.tenant_id} | "
                     f"{row.channel}:{row.external_account_id}")
    return done


def disconnect_store(tenant, channel: str, uninstall: bool = False) -> bool:
    """
    Disconnect the store's account(s) on this channel. Commits.

    The merchant's Disconnect button: an account the service couldn't
    disconnect stays connected, and this returns False so they can try again.
    uninstall=True: our rows go either way, because the store is leaving.
    """
    done = True
    for row in ChannelConnection.query.filter_by(tenant_id=tenant.tenant_id, channel=channel).all():
        if disconnect_account(tenant, row) or uninstall:
            db.session.delete(row)
        else:
            done = False
    db.session.commit()
    return done


# ── the store's connection ───────────────────────────────────────────────────

def is_shopify(tenant) -> bool:
    return (tenant.ecommerce_backend or "woocommerce") == "shopify"


def current(tenant, channel: str):
    """The store's connection on this channel, or None."""
    return (ChannelConnection.query
            .filter_by(tenant_id=tenant.tenant_id, channel=channel)
            .order_by(ChannelConnection.updated_at.desc())
            .first())


def opted_out(tenant, channel: str) -> bool:
    """tenants.features["<channel>_connect"] = false hides connecting for this store."""
    flag = (tenant.features or {}).get(f"{channel}_connect")
    return flag is False or str(flag).strip().lower() in ("false", "0", "off", "no")