"""
models/channel_link.py — which store customer a channel user (Instagram,
WhatsApp) has proven to be, and the sign-ins in flight.

Both tables live in each store's OWN database (not control-plane), so a link
made at Store A doesn't exist for Store B. See channel_link.py for the flow.

  channel_links          One row per channel user per store. Set only after
                         the customer signs in with the store's own login
                         (Shopify customer accounts, or the WooCommerce site
                         through the plugin); read on every channel message to
                         decide who is asking. WooCommerce rows also keep the
                         plugin-signed chat token (encrypted), sent on that
                         customer's order calls; Shopify rows keep none.
  channel_link_requests  A pending sign-in: created when the bot sends the
                         Sign in button, used once by the Shopify callback or
                         the plugin's completion call, valid for a few
                         minutes. The state value is stored hashed and the
                         PKCE verifier encrypted (unused for WooCommerce).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import UUID

from customer_crypto import EncryptedID, EncryptedString
from models.db_models import db


def _utcnow():
    return datetime.now(timezone.utc)


class ChannelLink(db.Model):
    __tablename__ = "channel_links"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    channel = db.Column(db.String(32), nullable=False)
    # The sender's ID on that channel (Instagram-scoped user ID, WhatsApp number).
    # Encrypted (deterministic), so the unique constraint and lookups still work.
    channel_user_id = db.Column(EncryptedID(128), nullable=False)
    # Numeric Shopify customer ID or WordPress user ID, the same form
    # conversations.customer_id holds.
    # Encrypted it is ~45-55 characters for up to 20 digits, so 64 still fits.
    customer_id = db.Column(EncryptedID(64), nullable=False, index=True)
    # Masked (r***@gmail.com) — shown back to the customer, never used to look up.
    email_display = db.Column(EncryptedString(255), nullable=True)
    linked_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    # Shown once on the customer's next message ("Linked to r***@…"), then cleared.
    notice_pending = db.Column(db.Boolean, nullable=False, default=True)
    # WooCommerce: the chat token the plugin signed for this customer
    # (identity.verify_channel_token), encrypted with tenant_crypto. Use the
    # link_token property. Added Dec 2026; channel_link.ensure_tables() adds
    # the column to existing store databases.
    link_token_encrypted = db.Column(db.Text, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("channel", "channel_user_id", name="uq_channel_links_user"),
    )

    def is_valid(self, now=None) -> bool:
        now = now or _utcnow()
        expires = self.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires is not None and expires > now

    @property
    def link_token(self) -> str:
        """The decrypted chat token, or "" (Shopify link, or it can't be decrypted)."""
        if not self.link_token_encrypted:
            return ""
        from tenant_crypto import decrypt_secret
        try:
            return decrypt_secret(self.link_token_encrypted) or ""
        except Exception:
            return ""


class ChannelLinkRequest(db.Model):
    __tablename__ = "channel_link_requests"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state_hash = db.Column(db.String(64), nullable=False, unique=True)
    channel = db.Column(db.String(32), nullable=False)
    channel_user_id = db.Column(EncryptedID(128), nullable=False)
    conversation_id = db.Column(UUID(as_uuid=True), nullable=True)
    code_verifier_encrypted = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
