"""
channel_admin.py — store admins managing the reply text from WhatsApp.

A WhatsApp number becomes a store admin by signing in once with the store's
own admin login. After that it can export the reply text as an Excel file and
send a filled-in file back (reply_csv.py), confirming with SAVE. Everything
else it sends goes to the normal chat, like anyone's.

Linking a number
  1. Anyone sends "admin". Not linked: a "Sign in as admin" button,
     {base}/channel-admin/start?s=<state> (routes/channel_admin.py).
  2. The start page names the store and the number, then Continue:
     Shopify: the store's OAuth consent in per-user (online) mode, with the
       app's own callback as redirect_uri (already in the app's redirect_urls)
       and our state. routes/shopify_oauth.py hands a state starting "cadm."
       to routes/channel_admin.shopify_callback: the HMAC is checked, the code
       exchanged for an online token (used for nothing, not kept); its
       associated_user proves a staff login of THAT store. The request is
       marked verified and the page asks "Link WhatsApp +91… to <store>?"
       with a Link button carrying a confirm code only that browser was shown,
       so a link someone else sends can't link a number without the admin
       seeing it. POST /channel-admin/confirm links the number.
     WooCommerce (plugin 1.0.21+, which reports features["channel_admin"]):
       <site>/wp-admin/admin.php?page=miraq-whatsapp-admin&s=<state>.
       WordPress makes them log in; the plugin page lets in administrators and
       shop managers, shows the number (GET channel-admin-request) and its
       Link button posts {state, name} to POST channel-admin-link, signed with
       the site key (routes/webhook_routes.py).
  Requests: state stored hashed, single use, 10 minutes. A linked number
  stays an admin for 90 days, until "admin sign out", or until the store
  removes it in its admin list.

In the chat (WhatsApp only), before the normal chat:
  "admin"              linked: what it can do; otherwise the sign-in button
  "export reply text"  the reply text as an .xlsx document (a private link
                       WhatsApp fetches, valid 30 minutes)
  a .csv / .xlsx file  read with reply_csv.check_upload. Any problem: the rows
                       are listed and nothing is kept (same as the admin page).
                       Changes: "Reply SAVE to apply, or CANCEL" (30 minutes).
  "save" / "cancel"    only while an import waits; otherwise normal chat
  "admin sign out"     unlinks this number
These replies are fixed text, not part of the store's reply text.

Not for Shopify stores on the public App Store app, which has no reply text
editing (offered()): there these messages go to the normal chat.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

CHANNELS = ("whatsapp",)
STATE_PREFIX = "cadm"
REQUEST_MINUTES = 10
PENDING_MINUTES = 30
FILE_LINK_MINUTES = 30
ADMIN_TTL_DAYS = 90
MAX_LISTED_PROBLEMS = 10
MAX_RECOMMENDED_CHARS = 700

START_PATH = "/channel-admin/start"
CONFIRM_PATH = "/channel-admin/confirm"
FILE_PATH = "/channel-admin/file"
# WooCommerce: the plugin's link page in wp-admin.
WP_PAGE = "miraq-whatsapp-admin"

CMD_ADMIN = "admin"
CMD_EXPORT = "export reply text"
CMD_SIGN_OUT = "admin sign out"
CMD_SAVE = "save"
CMD_CANCEL = "cancel"
_COMMANDS = {CMD_ADMIN, CMD_EXPORT, CMD_SIGN_OUT, CMD_SAVE, CMD_CANCEL}

FILE_TYPES = (".csv", ".xlsx")

# ── Chat text ────────────────────────────────────────────────────────────────
SIGN_IN_TEXT = "Sign in with your store admin login to manage MiraQ from this chat."
SIGN_IN_BUTTON = "Sign in as admin"
SIGN_IN_UNAVAILABLE = "Store admin sign-in isn't available for this store yet."
MENU_TEXT = ("You're signed in as a store admin.\n\n"
             "• *Export reply text*: get the reply text file\n"
             "• Send the filled-in file here to update the reply text\n"
             "• *Admin sign out*: unlink this number")
EXPORT_CAPTION = ("Fill in the \u201cYour message\u201d column (leave a cell empty to keep that "
                  "message as it is) and send the file back here.")
NOT_ADMIN_EXPORT = "Only a store admin can do this. Send *admin* to sign in."
NOT_ADMIN_FILE = "I can only read text messages here."
NOT_LINKED = "This number isn't linked as a store admin."
SIGNED_OUT = "This number is no longer linked as a store admin."
WRONG_TYPE = "Send the reply text file as .xlsx or .csv."
NO_CHANGES = "The file has no changes."
SAVED = "Saved. {count} {messages} updated."
CANCELLED = "Cancelled. Nothing was changed."
FILE_ERRORS = {
    "wrong_file": ("This doesn't look like the reply text file. Send *export reply text* to get "
                   "it, fill in the \u201cYour message\u201d column and send it back."),
    "not_utf8": ("Some characters, like emojis, were lost when this file was saved. Save it as "
                 ".xlsx (or \u201cCSV UTF-8\u201d) and send it again."),
    "empty": "The file is empty.",
    "too_big": "The file can be up to 1 MB.",
}


def _utcnow():
    return datetime.now(timezone.utc)


def _aware(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _plural(count: int, word: str) -> str:
    return word if count == 1 else word + "s"


def normalize(message: str) -> str:
    """"Export reply text!" → "export reply text"."""
    return re.sub(r"\s+", " ", str(message or "")).strip().strip(".!").strip().lower()


def mask_number(number: str) -> str:
    """"919876543210" → "+9198•••••210"."""
    digits = re.sub(r"\D", "", str(number or ""))
    if len(digits) <= 7:
        return "+" + digits if digits else ""
    return "+" + digits[:4] + "\u2022" * (len(digits) - 7) + digits[-3:]


# ── Tables ───────────────────────────────────────────────────────────────────

_ensured: set = set()
_ensure_lock = threading.Lock()


def ensure_tables(tenant) -> None:
    """Create the two tables in this store's database if missing.

    New stores get them at provisioning (routes/provisioning._per_tenant_tables);
    stores provisioned earlier get them here, on first use, once per process.
    """
    if not tenant or not tenant.db_name or tenant.db_name in _ensured:
        return
    from models import db
    from models.channel_admin import ChannelAdmin, ChannelAdminRequest
    from store_registry import get_engine_registry
    with _ensure_lock:
        if tenant.db_name in _ensured:
            return
        engine = get_engine_registry().get_engine(tenant.db_name)
        db.metadata.create_all(bind=engine, tables=[ChannelAdmin.__table__, ChannelAdminRequest.__table__],
                               checkfirst=True)
        _ensured.add(tenant.db_name)


# ── Who may sign in ──────────────────────────────────────────────────────────

def _wp_base(tenant) -> str:
    return str(getattr(tenant, "wp_base_url", "") or "").strip().rstrip("/")


def offered(tenant) -> bool:
    """False for a Shopify store on the public App Store app (no reply text there)."""
    if tenant is None or (tenant.ecommerce_backend or "woocommerce") != "shopify":
        return tenant is not None
    from shopify_apps import app_for_shop
    try:
        return bool(tenant.shopify_domain) and bool(app_for_shop(tenant.shopify_domain).custom)
    except Exception:
        return False


def sign_in_available(tenant) -> bool:
    """Shopify stores on a custom app. WooCommerce stores once their
    plugin reported the admin link page (features["channel_admin"]), with a
    site URL and site key on record."""
    if tenant is None:
        return False
    backend = tenant.ecommerce_backend or "woocommerce"
    if backend == "shopify":
        return offered(tenant)
    if backend != "woocommerce":
        return False
    import site_key
    return (bool((tenant.features or {}).get("channel_admin"))
            and bool(_wp_base(tenant))
            and bool(site_key.public_key_b64(tenant)))


def store_display_name(tenant) -> str:
    """
    The store's name as its admin knows it, for the link pages:
      1. the store's own name (Shopify shop name / WordPress site title), from
         its catalog loader when that is in memory (not built for this);
      2. the name of the store's connected WhatsApp Business account;
      3. the myshopify handle or site domain (routes/channel_link._store_label).
    """
    try:
        from store_registry import get_tenant_registry
        registry = get_tenant_registry()
        if registry is not None:
            for tenant_id, loader in registry.resident_loaders():
                if tenant_id == str(tenant.tenant_id):
                    name = str(getattr(loader, "store_name", "") or "").strip()
                    if name:
                        return name
                    break
    except Exception as e:
        logger.warning(f"channel_admin: store name from loader failed | tenant={tenant.tenant_id} | {e}")
    try:
        from models.channel_connection import ChannelConnection
        connection = (ChannelConnection.query
                      .filter_by(tenant_id=tenant.tenant_id, channel="whatsapp", status="active")
                      .first())
        name = str(getattr(connection, "display_name", "") or "").strip() if connection else ""
        # display_name can be the bare number when Meta gave no verified name.
        if name and not re.fullmatch(r"[\d\s+()-]+", name):
            return name
    except Exception as e:
        logger.warning(f"channel_admin: store name from WhatsApp failed | tenant={tenant.tenant_id} | {e}")
    from routes.channel_link import _store_label
    return _store_label(tenant)


def store_link_url(tenant, state: str) -> str:
    """WooCommerce: the plugin's link page in wp-admin."""
    from urllib.parse import urlencode
    return f"{_wp_base(tenant)}/wp-admin/admin.php?" + urlencode({"page": WP_PAGE, "s": state})


# ── Requests (a sign-in in flight) ───────────────────────────────────────────

def create_request(tenant, channel: str, channel_user_id: str) -> str:
    """Store a pending link and return the start page URL for the button."""
    from channel_link import public_base_url
    from models import db
    from models.channel_admin import ChannelAdminRequest

    state = f"{STATE_PREFIX}.{uuid.UUID(str(tenant.tenant_id)).hex}.{secrets.token_urlsafe(32)}"
    db.session.add(ChannelAdminRequest(
        state_hash=_hash(state),
        channel=channel,
        channel_user_id=channel_user_id,
        expires_at=_utcnow() + timedelta(minutes=REQUEST_MINUTES),
    ))
    db.session.commit()
    return f"{public_base_url()}{START_PATH}?s={state}"


def is_admin_state(state: str) -> bool:
    return str(state or "").startswith(STATE_PREFIX + ".")


def tenant_from_state(state: str):
    """The store named in the state (not proof of anything by itself)."""
    from models import Tenant
    parts = str(state or "").split(".", 2)
    if len(parts) != 3 or parts[0] != STATE_PREFIX or not parts[2]:
        return None
    try:
        key = uuid.UUID(hex=parts[1])
    except (ValueError, AttributeError):
        return None
    return Tenant.query.get(key)


def pending_request(state: str):
    """The unused, unexpired request for this state in the bound store, or None."""
    from models.channel_admin import ChannelAdminRequest
    row = ChannelAdminRequest.query.filter_by(state_hash=_hash(state)).first()
    if row is None or row.used_at is not None or _aware(row.expires_at) <= _utcnow():
        return None
    return row


def verify_request(state: str, admin_name: str) -> Optional[str]:
    """Shopify, after the staff login: mark the request verified and return
    the confirm code for the Link button (None if the request is gone)."""
    from models import db
    row = pending_request(state)
    if row is None:
        return None
    code = secrets.token_urlsafe(24)
    row.verified_at = _utcnow()
    row.confirm_hash = _hash(code)
    row.admin_name = (admin_name or "")[:255] or None
    db.session.commit()
    return code


def consume_request(state: str, confirm_code: Optional[str] = None):
    """Use the request once. With confirm_code (Shopify), only a verified
    request whose code matches. Atomic, so a repeated Link gets nothing."""
    from models import db
    from models.channel_admin import ChannelAdminRequest
    now = _utcnow()
    query = ChannelAdminRequest.query.filter(
        ChannelAdminRequest.state_hash == _hash(state),
        ChannelAdminRequest.used_at.is_(None),
        ChannelAdminRequest.expires_at > now,
    )
    if confirm_code is not None:
        query = query.filter(ChannelAdminRequest.verified_at.isnot(None),
                             ChannelAdminRequest.confirm_hash == _hash(confirm_code))
    n = query.update({ChannelAdminRequest.used_at: now}, synchronize_session=False)
    db.session.commit()
    if n != 1:
        return None
    return ChannelAdminRequest.query.filter_by(state_hash=_hash(state)).first()


# ── Linked admins ────────────────────────────────────────────────────────────

def find_admin(channel: str, channel_user_id: str):
    """The linked, unexpired admin row for this number in the bound store, or None."""
    from models.channel_admin import ChannelAdmin
    row = ChannelAdmin.query.filter_by(channel=channel, channel_user_id=channel_user_id).first()
    return row if row is not None and row.is_valid() else None


def link_admin(channel: str, channel_user_id: str, admin_name: str = ""):
    """Make this number an admin of the bound store (or renew it)."""
    from models import db
    from models.channel_admin import ChannelAdmin
    now = _utcnow()
    row = ChannelAdmin.query.filter_by(channel=channel, channel_user_id=channel_user_id).first()
    if row is None:
        row = ChannelAdmin(channel=channel, channel_user_id=channel_user_id)
        db.session.add(row)
    row.number_display = mask_number(channel_user_id)
    row.admin_name = (admin_name or "")[:255] or None
    row.linked_at = now
    row.expires_at = now + timedelta(days=ADMIN_TTL_DAYS)
    row.pending_replies = None
    row.pending_until = None
    db.session.commit()
    return row


def list_admins() -> List[dict]:
    """The bound store's linked numbers, newest first, for its admin list."""
    from models.channel_admin import ChannelAdmin
    rows = ChannelAdmin.query.order_by(ChannelAdmin.linked_at.desc()).all()
    now = _utcnow()
    return [{
        "id": str(r.id),
        "channel": r.channel,
        "number": r.number_display,
        "name": r.admin_name or "",
        "linked_at": _aware(r.linked_at).isoformat(),
        "expires_at": _aware(r.expires_at).isoformat(),
        "active": r.is_valid(now),
    } for r in rows]


def remove_admin(admin_id: str) -> bool:
    from models import db
    from models.channel_admin import ChannelAdmin
    try:
        key = uuid.UUID(str(admin_id))
    except (ValueError, AttributeError, TypeError):
        return False
    row = db.session.get(ChannelAdmin, key)
    if row is None:
        return False
    db.session.delete(row)
    db.session.commit()
    return True


# ── Export link ──────────────────────────────────────────────────────────────

def file_token(tenant) -> str:
    """A private token for the export link: the store and an expiry, encrypted."""
    from tenant_crypto import encrypt_secret
    return encrypt_secret(json.dumps({
        "t": str(tenant.tenant_id),
        "e": int(time.time()) + FILE_LINK_MINUTES * 60,
    }))


def tenant_from_file_token(token: str):
    """The store for an unexpired export token, or None."""
    from models import Tenant
    from tenant_crypto import decrypt_secret
    try:
        data = json.loads(decrypt_secret(token) or "")
        if int(data["e"]) < time.time():
            return None
        return Tenant.query.get(uuid.UUID(str(data["t"])))
    except Exception:
        return None


def file_url(tenant) -> str:
    from urllib.parse import quote
    from channel_link import public_base_url
    import reply_csv
    return f"{public_base_url()}{FILE_PATH}/{reply_csv.XLSX_FILENAME}?k={quote(file_token(tenant), safe='')}"


# ── The chat ─────────────────────────────────────────────────────────────────

def wants(channel: str, message: str, has_file: bool) -> bool:
    """Cheap check before any database work: could this be for us?"""
    return channel in CHANNELS and (has_file or normalize(message) in _COMMANDS)


def handle(tenant, channel: str, user_id: str, message: str,
           file_bytes: Optional[bytes] = None, filename: str = "",
           file_too_big: bool = False) -> Optional[List[dict]]:
    """
    The admin reply for this message, as WhatsApp message objects, or None to
    let the normal chat answer. The store's database must be bound.
    """
    if not wants(channel, message, file_bytes is not None) or not offered(tenant):
        return None
    from channels import whatsapp as wa

    ensure_tables(tenant)
    command = normalize(message)
    admin = find_admin(channel, user_id)

    if file_bytes is not None:
        if admin is None:
            return [wa.text_message(user_id, NOT_ADMIN_FILE)]
        if file_too_big:
            return [wa.text_message(user_id, FILE_ERRORS["too_big"])]
        return _import(tenant, admin, user_id, file_bytes, filename)

    if command == CMD_ADMIN:
        if admin is not None:
            return [_menu(user_id)]
        if not sign_in_available(tenant):
            return [wa.text_message(user_id, SIGN_IN_UNAVAILABLE)]
        url = create_request(tenant, channel, user_id)
        logger.info(f"channel_admin: sign-in offered | tenant={tenant.tenant_id} | {channel}")
        return [wa.link_message(user_id, SIGN_IN_TEXT, SIGN_IN_BUTTON, url)]

    if command == CMD_EXPORT:
        if admin is None:
            return [wa.text_message(user_id, NOT_ADMIN_EXPORT)]
        import reply_csv
        logger.info(f"channel_admin: export | tenant={tenant.tenant_id} | {channel}")
        _learn_store_timezone(tenant)
        return [wa.document_message(user_id, file_url(tenant), reply_csv.XLSX_FILENAME, EXPORT_CAPTION)]

    if command == CMD_SIGN_OUT:
        if admin is None:
            return [wa.text_message(user_id, NOT_LINKED)]
        remove_admin(str(admin.id))
        logger.info(f"channel_admin: signed out | tenant={tenant.tenant_id} | {channel}")
        return [wa.text_message(user_id, SIGNED_OUT)]

    # SAVE / CANCEL mean something only while an import waits.
    waiting = admin.pending() if admin is not None else None
    if waiting is None:
        return None
    if command == CMD_CANCEL:
        _clear_pending(admin)
        return [wa.text_message(user_id, CANCELLED)]
    return _save(tenant, admin, user_id, waiting)


def _learn_store_timezone(tenant) -> None:
    """Shopify store: read its time zone the first time, so the file's
    "Edited on" shows store time. WordPress stores learn it from the plugin."""
    import store_timezone
    from models import db
    if (tenant.ecommerce_backend or "woocommerce") != "shopify" or not tenant.shopify_domain:
        return
    if not store_timezone.ensure_shopify(tenant):
        return
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"channel_admin: store time zone not saved | tenant={tenant.tenant_id} | {e}")


def notify_linked(tenant, channel_user_id: str) -> bool:
    """Send the admin menu to the number just linked (whatsapp_push.py), so the
    admin needn't send "admin" first. True if sent."""
    import whatsapp_push
    return whatsapp_push.send(tenant, channel_user_id, [_menu(channel_user_id)])


def _menu(user_id: str) -> dict:
    from channels import whatsapp as wa
    from channels.common import ReplyOption, encode_reply_id
    return wa.buttons_message(user_id, MENU_TEXT, [
        ReplyOption(encode_reply_id("s", CMD_EXPORT), "Export reply text"),
        ReplyOption(encode_reply_id("s", CMD_SIGN_OUT), "Admin sign out"),
    ])


def _clear_pending(admin) -> None:
    from models import db
    admin.pending_replies = None
    admin.pending_until = None
    db.session.commit()


def problems_text(problems: List[dict], intro: str) -> str:
    lines = [intro]
    for p in problems[:MAX_LISTED_PROBLEMS]:
        where = f"Row {p.get('row')}" + (f" ({p['name']})" if p.get("name") else "")
        lines.append(f"• {where}: {p.get('message', '')}")
    more = len(problems) - MAX_LISTED_PROBLEMS
    if more > 0:
        lines.append(f"…and {more} more.")
    return "\n".join(lines)


def _recommended_text(texts: dict, features) -> str:
    """The recommended placeholders the file removes, by message; "" if none.
    Kept short: WhatsApp allows 1024 characters in a message with buttons."""
    import reply_texts
    dropped = reply_texts.dropped(texts, features)
    if not dropped:
        return ""
    lines = []
    for key, names in dropped.items():
        line = f"• {reply_texts.get_message(key).label}: " + ", ".join("{" + n + "}" for n in names)
        if sum(len(x) + 1 for x in lines) + len(line) > MAX_RECOMMENDED_CHARS:
            lines.append(f"…and {len(dropped) - len(lines)} more.")
            break
        lines.append(line)
    return "\n\nWe recommend keeping these in the text:\n" + "\n".join(lines) + "\n\n"


def _import(tenant, admin, user_id: str, data: bytes, filename: str) -> List[dict]:
    import reply_csv
    from channels import whatsapp as wa
    from models import db

    name = str(filename or "").strip().lower()
    if name and not name.endswith(FILE_TYPES):
        return [wa.text_message(user_id, WRONG_TYPE)]
    try:
        result = reply_csv.check_upload(data, tenant.features, admin.admin_name or "")
    except reply_csv.CsvError as e:
        logger.info(f"channel_admin: file refused | tenant={tenant.tenant_id} | {e.kind}")
        _clear_pending(admin)
        return [wa.text_message(user_id, FILE_ERRORS.get(e.kind, FILE_ERRORS["wrong_file"]))]

    logger.info(f"channel_admin: file read | tenant={tenant.tenant_id} | "
                f"changed={result['changed']} problems={len(result['problems'])}")
    if result["problems"]:
        _clear_pending(admin)
        return [wa.text_message(user_id, problems_text(
            result["problems"], "Nothing was saved. Fix these rows and send the file again:"))]
    if not result["changed"]:
        _clear_pending(admin)
        return [wa.text_message(user_id, NO_CHANGES)]

    admin.pending_replies = result["texts"]
    admin.pending_until = _utcnow() + timedelta(minutes=PENDING_MINUTES)
    db.session.commit()

    from channels.common import ReplyOption, encode_reply_id
    count = result["changed"]
    body = (f"{count} {_plural(count, 'message')} will change."
            + (_recommended_text(result["texts"], tenant.features) or " ")
            + "Reply *SAVE* to apply, or *CANCEL*.")
    return [wa.buttons_message(user_id, body, [
        ReplyOption(encode_reply_id("s", CMD_SAVE), "Save"),
        ReplyOption(encode_reply_id("s", CMD_CANCEL), "Cancel"),
    ])]


def _save(tenant, admin, user_id: str, waiting: dict) -> List[dict]:
    import reply_texts
    from channels import whatsapp as wa
    from models import db

    errors = reply_texts.apply_to_tenant(tenant, waiting,
                                         reply_texts.editor(admin.admin_name or "", "whatsapp"))
    if errors:
        # The rules changed since the file was read (a new code version).
        _clear_pending(admin)
        lines = []
        for key, msg in list(errors.items())[:MAX_LISTED_PROBLEMS]:
            known = reply_texts.get_message(key)
            lines.append(f"• {known.label if known else key}: {msg}")
        return [wa.text_message(user_id, "\n".join(["Nothing was saved:"] + lines))]
    admin.pending_replies = None
    admin.pending_until = None
    db.session.commit()
    count = len(waiting)
    logger.info(f"channel_admin: saved | tenant={tenant.tenant_id} | changed={sorted(waiting)}")
    return [wa.text_message(user_id, SAVED.format(count=count, messages=_plural(count, "message")))]
