"""
Messages MiraQ sends to a WhatsApp chat on its own, outside a customer turn:
"You're signed in" after a shopper signs in, and the admin menu after a
number is linked as a store admin.

Sent through the WhatsApp webhook service, like Instagram's:
POST <WHATSAPP_WEBHOOK_URL>/internal/send-message, header X-MiraQ-Channel-Key,
body {"channel_account_id": <phone number ID>, "recipient_id": <wa_id>,
"messages": [WhatsApp messages, as /chat/channel returns them]}.

Every failure is logged and returns False; the sign-in or link itself still
stands, and the pages fall back to "go back to WhatsApp and send ...".
WhatsApp only delivers these inside the 24-hour window after the customer's
last message, which always holds here: the link was asked for from the chat
a few minutes earlier.
"""

import os
import re

from chat_logger import get_logger

logger = get_logger("miraq_chat")

_TIMEOUT_S = 20   # the webhook service may look up the token first


def connection(tenant):
    """This store's active WhatsApp connection, or None (also when the lookup
    fails: callers have already linked, and only skip the message)."""
    from models.channel_connection import ChannelConnection
    try:
        return (ChannelConnection.query
                .filter_by(tenant_id=tenant.tenant_id, channel="whatsapp", status="active")
                .first())
    except Exception as e:
        logger.error(f"whatsapp_push: connection lookup failed | tenant={tenant.tenant_id} | {e}")
        from models import db
        db.session.rollback()
        return None


def chat_url(conn) -> str:
    """wa.me link to the store's WhatsApp number; "" when no number is saved
    (a connection added by hand)."""
    digits = re.sub(r"\D", "", str(getattr(conn, "phone_display", "") or ""))
    return f"https://wa.me/{digits}" if 8 <= len(digits) <= 15 else ""


def send(tenant, recipient_id: str, messages: list) -> bool:
    """Send messages to the customer's WhatsApp chat. True if sent."""
    conn = connection(tenant)
    if conn is None or conn.token_status == "invalid" or not conn.external_account_id:
        logger.info(f"whatsapp_push: not sent | no usable WhatsApp connection | tenant={tenant.tenant_id}")
        return False
    webhook_url = os.getenv("WHATSAPP_WEBHOOK_URL", "").strip().rstrip("/")
    if not webhook_url:
        logger.info("whatsapp_push: not sent | WHATSAPP_WEBHOOK_URL not set")
        return False

    import requests
    from app_config import CHANNEL_API_KEY

    try:
        resp = requests.post(
            f"{webhook_url}/internal/send-message",
            json={
                "channel_account_id": str(conn.external_account_id),
                "recipient_id": str(recipient_id),
                "messages": messages,
            },
            headers={"X-MiraQ-Channel-Key": CHANNEL_API_KEY},
            timeout=_TIMEOUT_S,
        )
        sent = resp.status_code == 200 and bool((resp.json() or {}).get("sent"))
    except Exception as e:
        logger.error(f"whatsapp_push: failed | tenant={tenant.tenant_id} | {e}")
        return False
    if not sent:
        logger.warning(f"whatsapp_push: not sent by webhook service | tenant={tenant.tenant_id} | "
                       f"status={resp.status_code}")
        return False
    logger.info(f"whatsapp_push: sent | tenant={tenant.tenant_id}")
    return True
