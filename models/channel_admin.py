"""
models/channel_admin.py — WhatsApp numbers linked as store admins, and the
links in flight. See channel_admin.py for the flow.

Both tables live in each store's OWN database (like models/channel_link.py),
so an admin of Store A is nothing at Store B.

  channel_admins          One row per linked number per store. Set only after
                          someone signed in with the store's admin login
                          (Shopify staff, or a WordPress administrator or shop
                          manager through the plugin). Also holds an import
                          waiting for SAVE (pending_replies, until pending_until).
  channel_admin_requests  A link in flight: made when the bot sends the
                          "Sign in as store admin" button, used once, valid for
                          a few minutes. The state is stored hashed. Shopify
                          marks it verified after the staff login and stores a
                          hashed confirm code for the Link button.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import UUID

from customer_crypto import EncryptedID, EncryptedString
from models.db_models import db


def _utcnow():
    return datetime.now(timezone.utc)


def _aware(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class ChannelAdmin(db.Model):
    __tablename__ = "channel_admins"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    channel = db.Column(db.String(32), nullable=False)
    # The WhatsApp number (wa_id). Encrypted (deterministic) like channel_links.
    channel_user_id = db.Column(EncryptedID(128), nullable=False)
    # Shown in the store's admin list: "+9198•••••210".
    number_display = db.Column(EncryptedString(64), nullable=False)
    # Who signed in: Shopify staff name / WordPress display name.
    admin_name = db.Column(EncryptedString(255), nullable=True)
    linked_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    # An uploaded file's changes, waiting for SAVE: {key: text}.
    pending_replies = db.Column(db.JSON, nullable=True)
    pending_until = db.Column(db.DateTime(timezone=True), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("channel", "channel_user_id", name="uq_channel_admins_user"),
    )

    def is_valid(self, now=None) -> bool:
        expires = _aware(self.expires_at)
        return expires is not None and expires > (now or _utcnow())

    def pending(self, now=None):
        """The waiting changes, or None once SAVE's time is up."""
        until = _aware(self.pending_until)
        if not self.pending_replies or until is None or until <= (now or _utcnow()):
            return None
        return dict(self.pending_replies)


class ChannelAdminRequest(db.Model):
    __tablename__ = "channel_admin_requests"

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state_hash = db.Column(db.String(64), nullable=False, unique=True)
    channel = db.Column(db.String(32), nullable=False)
    channel_user_id = db.Column(EncryptedID(128), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    # Shopify: set by the staff login callback; the Link button must send the
    # confirm code that only that browser was shown.
    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    confirm_hash = db.Column(db.String(64), nullable=True)
    admin_name = db.Column(EncryptedString(255), nullable=True)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
