"""
routes/webhook_routes.py — Pushes FROM a tenant's WordPress plugin.

POST /webhooks/woocommerce/<license_id>/branding-push
    The plugin's Branding tab fires this right after a successful save, so a
    logo/header change reaches the widget immediately instead of waiting up
    to 24h for RefreshScheduler's branding sweep (widget_branding.py). The
    sweep stays in place as the fallback, so a failed push still self-heals.

POST /webhooks/woocommerce/<license_id>/support-push
    The plugin's Support tab fires this after a save: the store's human
    handoff (WhatsApp) settings, body {"handoff": {...}}. Same fallback — the
    daily sweep reads the same block from the plugin's branding route.
    Signed with purpose "support-push".

POST /webhooks/woocommerce/<license_id>/docs-push
    The plugin's Store Info tab fires this after a save, and again (at most
    once a minute) when one of the chosen pages is edited. The body carries
    no page content: the backend re-reads the public miraq/v1/store-docs
    route itself (store_docs/fetch.py). Same daily-sweep fallback.
    Signed with purpose "docs-push".

GET  /webhooks/woocommerce/<license_id>/docs
POST /webhooks/woocommerce/<license_id>/docs-upload
POST /webhooks/woocommerce/<license_id>/docs-delete
    The Store Info tab's uploaded Word documents (store_docs/uploads.py): list
    them (with the store's usage and limits), add one — body {"filename",
    "title" (optional), "content_b64"}, the whole file in the signed body so
    nothing about it can be swapped — or delete one, body {"id"}. The plugin
    keeps no copy; the parsed text lives in the store's own database.
    Signed with purposes "docs-list", "docs-upload" and "docs-delete".

GET  /webhooks/woocommerce/<license_id>/instagram
POST /webhooks/woocommerce/<license_id>/instagram-start
POST /webhooks/woocommerce/<license_id>/instagram-settings
POST /webhooks/woocommerce/<license_id>/instagram-disconnect
    The plugin's Instagram tab (routes/instagram_connect.py): the store's
    connection status; a link from the webhook service that starts the
    Instagram login in a new tab, {"connect_url"}; the switches, body any of
    {"ai_replies", "text_only"} as booleans; and disconnecting (through the
    webhook service). Each answers with the status; 502 {"error"} when the
    service didn't answer. Signed with purposes
    "instagram-status", "instagram-start", "instagram-settings" and
    "instagram-disconnect".

GET  /webhooks/woocommerce/<license_id>/whatsapp
POST /webhooks/woocommerce/<license_id>/whatsapp-start
POST /webhooks/woocommerce/<license_id>/whatsapp-settings
POST /webhooks/woocommerce/<license_id>/whatsapp-disconnect
    The plugin's WhatsApp tab (routes/whatsapp_connect.py): the store's
    connected number; a link from the webhook service to the signup pop-up,
    {"connect_url"}; the switch, body {"text_only": bool} (plugin 1.0.21+); and
    disconnecting (through the webhook service). Each answers with the status;
    502 {"error"} when the service didn't answer. Signed with purposes "whatsapp-status", "whatsapp-start", "whatsapp-settings"
    and "whatsapp-disconnect".

POST /webhooks/woocommerce/<license_id>/channel-sign-in
    The plugin (1.0.17+) reports once per version, after it is installed or
    updated, what it serves for Instagram/WhatsApp chats: body
    {"version", "supports": [...]}. "channel_sign_in" is the shopper sign-in
    page (turns on the chat's Sign in button, channel_link.sign_in_available);
    "channel_cart" (1.0.18+) is the cart link that reorder and the cart
    buttons open (channels/cart.py). 1.0.17 sends no "supports": sign-in only.
    Each sets tenants.features[<name>]. Signed with purpose "channel-sign-in".

POST /webhooks/woocommerce/<license_id>/channel-link
    The plugin's sign-in page, after the shopper chose "Link this chat":
    body {"state", "token"} — the state from the chat's Sign in link and the
    chat token the plugin signed for that shopper (identity.verify_channel_token).
    Uses the state once, saves the link with the token (encrypted) and, on
    Instagram, sends "You're signed in" in the chat. The plugin then sends
    the shopper to /channel-link/done. Errors carry a message for the shopper.
    Signed with purpose "channel-link".

GET  /webhooks/woocommerce/<license_id>/replies
POST /webhooks/woocommerce/<license_id>/replies
    The plugin's Bot replies tab (reply_texts.py): the chat's standard
    messages with this store's wording, and saving edited ones, body
    {"replies": {key: text}} with only the messages that changed (empty or
    null puts one back to its default). If any text breaks the rules nothing
    is saved and the answer lists them, {"error", "errors": {key: message}}.
    If a text drops a recommended placeholder nothing is saved either: a 409
    with {"error", "notices": {key: notice}}, until those keys are sent in
    "confirmed": [key]. A plugin that sends no "confirmed" gets no notices.
    The plugin keeps no copy. Signed with purposes "replies-list" and
    "replies-save".

GET  /webhooks/woocommerce/<license_id>/replies-csv
POST /webhooks/woocommerce/<license_id>/replies-csv-check
    The same tab's CSV download, {"filename", "content"}, and reading a
    filled-in file, body {"content_b64", "editor"}. Reading saves nothing: it answers
    with the texts to show and anything to fix (reply_csv.check_upload), or
    {"error"} with a 400 for a file that can't be used. Signed with purposes
    "replies-csv" and "replies-csv-check".

GET  /webhooks/woocommerce/<license_id>/channel-admin-request?s=<state>
POST /webhooks/woocommerce/<license_id>/channel-admin-link
    The plugin's "Link WhatsApp" page in wp-admin (plugin 1.0.21+, for
    administrators and shop managers; channel_admin.py). GET answers what is
    being linked, {"number", "store"}, or {"error"} with 410 once the link
    expired or was used. POST {"state", "name"} uses the state once, makes
    that WhatsApp number a store admin and sends it the admin menu; answers
    {"number", "notified", "chat_url"} (chat_url "" when the store's number
    isn't saved). Signed with purposes
    "channel-admin-request" and "channel-admin-link".

GET  /webhooks/woocommerce/<license_id>/channel-admins
POST /webhooks/woocommerce/<license_id>/channel-admins-remove
    The WhatsApp tab's list of numbers linked as store admins, {"admins": [...]},
    and unlinking one, body {"id"}. Signed with purposes "channel-admins-list"
    and "channel-admins-remove".

Catalog push (the reference's /catalog-push) is deliberately NOT here — per
the conversion plan's D2 it is adopted only if a tenant's host WAFs
backend-initiated WooCommerce calls; the catalog-version probe covers
freshness otherwise.

Tenant resolution rides the normal middleware (X-MiraQ-License-Id), so
g.tenant is already set and validated. The <license_id> path segment must
match that header — otherwise a caller holding tenant A's credentials could
post to tenant B's URL and have it silently applied to A. Auth: the request
is signed with the store's own site key (site_key.py, purpose
"branding-push").
"""

from flask import Blueprint, g, jsonify, request

import site_key
from chat_logger import get_logger
from models import db

logger = get_logger("miraq_chat")

webhook_bp = Blueprint("webhooks", __name__)

def _verify_store(tenant_row, purpose: str = "branding-push") -> bool:
    if site_key.verify_signed_request(tenant_row, purpose):
        logger.info(f"{purpose}: authenticated with the site key | tenant={tenant_row.license_id}")
        return True
    return False


@webhook_bp.route("/webhooks/woocommerce/<license_id>/branding-push", methods=["POST"])
def woocommerce_branding_push(license_id):
    tenant_row = g.__dict__.get("tenant")
    if tenant_row is None:
        # Unreachable in practice — _resolve_tenant already 400/404'd.
        return jsonify({"error": "unknown tenant"}), 404

    if license_id != tenant_row.license_id:
        logger.warning(
            f"BrandingPush: path/header tenant mismatch | path={license_id!r} "
            f"header={tenant_row.license_id!r}"
        )
        return jsonify({"error": "tenant mismatch"}), 400

    if not _verify_store(tenant_row):
        logger.warning(f"BrandingPush: invalid credentials | tenant={license_id}")
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        logger.warning(f"BrandingPush: malformed payload | tenant={license_id}")
        return jsonify({"error": "malformed payload"}), 400

    image_url = payload.get("image_url", "") or ""
    text = payload.get("text", "") or ""

    # Synchronous: one small row write. Tenant is a control-plane model, so
    # _TenantRoutingSession sends this commit to the main DB even though the
    # request has the tenant's own engine bound.
    from widget_branding import store_widget_branding
    try:
        store_widget_branding(tenant_row, image_url=image_url, text=text)
    except Exception as e:
        db.session.rollback()
        logger.error(f"BrandingPush: write failed | tenant={license_id} | {e}", exc_info=True)
        return jsonify({"error": "write failed"}), 500

    logger.info(f"BrandingPush: updated | tenant={license_id}")
    return jsonify({"status": "ok"}), 200

@webhook_bp.route("/webhooks/woocommerce/<license_id>/support-push", methods=["POST"])
def woocommerce_support_push(license_id):
    tenant_row = g.__dict__.get("tenant")
    if tenant_row is None:
        return jsonify({"error": "unknown tenant"}), 404

    if license_id != tenant_row.license_id:
        logger.warning(
            f"SupportPush: path/header tenant mismatch | path={license_id!r} "
            f"header={tenant_row.license_id!r}"
        )
        return jsonify({"error": "tenant mismatch"}), 400

    if not _verify_store(tenant_row, "support-push"):
        logger.warning(f"SupportPush: invalid credentials | tenant={license_id}")
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True)
    handoff = payload.get("handoff") if isinstance(payload, dict) else None

    import handoff_settings
    try:
        if not handoff_settings.apply_to_tenant(tenant_row, handoff):
            logger.warning(f"SupportPush: malformed payload | tenant={license_id}")
            return jsonify({"error": "malformed payload"}), 400
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error(f"SupportPush: write failed | tenant={license_id} | {e}", exc_info=True)
        return jsonify({"error": "write failed"}), 500

    saved = handoff_settings.from_features(tenant_row.features)
    logger.info(
        f"SupportPush: updated | tenant={license_id} | enabled={saved.enabled} "
        f"usable={saved.usable}"
    )
    return jsonify({"status": "ok"}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/docs-push", methods=["POST"])
def woocommerce_docs_push(license_id):
    tenant_row = g.__dict__.get("tenant")
    if tenant_row is None:
        return jsonify({"error": "unknown tenant"}), 404

    if license_id != tenant_row.license_id:
        logger.warning(
            f"DocsPush: path/header tenant mismatch | path={license_id!r} "
            f"header={tenant_row.license_id!r}"
        )
        return jsonify({"error": "tenant mismatch"}), 400

    if not _verify_store(tenant_row, "docs-push"):
        logger.warning(f"DocsPush: invalid credentials | tenant={license_id}")
        return jsonify({"error": "unauthorized"}), 401

    from store_docs.fetch import fetch_and_store_store_docs
    if fetch_and_store_store_docs(tenant_row, reason="push"):
        _refresh_routing(tenant_row)
        return jsonify({"status": "ok"}), 200
    return jsonify({"status": "not updated"}), 502


# ── uploaded documents (Store Info tab) ──────────────────────────────────────

def _refresh_routing(tenant_row) -> None:
    """Rebuild the store's document index now (in the background), so the
    change just saved is searchable at once instead of after the next message."""
    try:
        from doc_routing.context import refresh
        refresh(tenant_row, g.__dict__.get("store_loader"))
    except Exception as e:
        logger.warning(f"doc routing refresh failed | tenant={getattr(tenant_row, 'license_id', None)} | {e}")


def _store_call(license_id: str, purpose: str, label: str):
    """(tenant_row, None) for a signed call from this store's plugin, or
    (None, error response)."""
    tenant_row = g.__dict__.get("tenant")
    if tenant_row is None:
        return None, (jsonify({"error": "unknown tenant"}), 404)
    if license_id != tenant_row.license_id:
        logger.warning(f"{label}: path/header tenant mismatch | path={license_id!r} "
                       f"header={tenant_row.license_id!r}")
        return None, (jsonify({"error": "tenant mismatch"}), 400)
    if not _verify_store(tenant_row, purpose):
        logger.warning(f"{label}: invalid credentials | tenant={license_id}")
        return None, (jsonify({"error": "unauthorized"}), 401)
    return tenant_row, None


@webhook_bp.route("/webhooks/woocommerce/<license_id>/docs", methods=["GET"])
def woocommerce_docs_list(license_id):
    tenant_row, err = _store_call(license_id, "docs-list", "DocsList")
    if err:
        return err
    from store_docs import uploads
    try:
        return jsonify({"documents": uploads.list_uploads(tenant_row),
                        "usage": uploads.usage(tenant_row)}), 200
    except Exception as e:
        logger.error(f"DocsList: failed | tenant={license_id} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't load your documents right now. Try again in a minute."}), 503


@webhook_bp.route("/webhooks/woocommerce/<license_id>/docs-upload", methods=["POST"])
def woocommerce_docs_upload(license_id):
    from store_docs import uploads
    # base64 adds a third; anything much bigger than the limit is refused unread.
    if (request.content_length or 0) > uploads.MAX_TOTAL_BYTES * 4 // 3 + 64 * 1024:
        return jsonify({"error": f"Documents can be up to {uploads._mb(uploads.MAX_TOTAL_BYTES)} in total."}), 413

    tenant_row, err = _store_call(license_id, "docs-upload", "DocsUpload")
    if err:
        return err
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("content_b64"), str):
        return jsonify({"error": "malformed payload"}), 400

    import base64
    import binascii
    try:
        data = base64.b64decode(payload["content_b64"], validate=True)
    except (binascii.Error, ValueError):
        return jsonify({"error": "malformed payload"}), 400

    try:
        saved = uploads.add_upload(tenant_row, str(payload.get("filename") or ""), data,
                                   title=str(payload.get("title") or ""))
    except uploads.UploadError as e:
        logger.info(f"DocsUpload: refused | tenant={license_id} | {e}")
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error(f"DocsUpload: failed | tenant={license_id} | {type(e).__name__}: {e}", exc_info=True)
        return jsonify({"error": "MiraQ couldn't save the document right now. Try again in a minute."}), 503
    _refresh_routing(tenant_row)
    return jsonify({"status": "ok", "document": saved, "usage": uploads.usage(tenant_row)}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/docs-delete", methods=["POST"])
def woocommerce_docs_delete(license_id):
    tenant_row, err = _store_call(license_id, "docs-delete", "DocsDelete")
    if err:
        return err
    payload = request.get_json(silent=True)
    upload_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(upload_id, str) or not upload_id:
        return jsonify({"error": "malformed payload"}), 400
    from store_docs import uploads
    try:
        found = uploads.delete_upload(tenant_row, upload_id)
        usage = uploads.usage(tenant_row)
    except Exception as e:
        logger.error(f"DocsDelete: failed | tenant={license_id} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't delete the document right now. Try again in a minute."}), 503
    if found:
        _refresh_routing(tenant_row)
    # Already gone counts as done: the plugin's list just refreshes.
    return jsonify({"status": "ok" if found else "not found", "usage": usage}), 200


# ── Instagram (the plugin's Instagram tab) ───────────────────────────────────

_IG_UNAVAILABLE = "Instagram isn't available for your store yet. Contact MiraQ support to turn it on."


@webhook_bp.route("/webhooks/woocommerce/<license_id>/instagram", methods=["GET"])
def woocommerce_instagram_status(license_id):
    tenant_row, err = _store_call(license_id, "instagram-status", "InstagramStatus")
    if err:
        return err
    from routes import instagram_connect
    return jsonify(instagram_connect.status(tenant_row)), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/instagram-start", methods=["POST"])
def woocommerce_instagram_start(license_id):
    tenant_row, err = _store_call(license_id, "instagram-start", "InstagramStart")
    if err:
        return err
    from routes import instagram_connect
    if not instagram_connect.is_offered(tenant_row):
        return jsonify({"error": _IG_UNAVAILABLE}), 404
    url = instagram_connect.start(tenant_row)
    if not url:
        return jsonify({"error": "Instagram can't be connected right now. Please try again later."}), 502
    return jsonify({"connect_url": url}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/instagram-settings", methods=["POST"])
def woocommerce_instagram_settings(license_id):
    tenant_row, err = _store_call(license_id, "instagram-settings", "InstagramSettings")
    if err:
        return err
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "malformed payload"}), 400
    from routes import instagram_connect
    if not instagram_connect.update_settings(tenant_row, payload):
        return jsonify({"error": "Instagram isn't connected."}), 404
    status = instagram_connect.status(tenant_row)
    logger.info(f"InstagramSettings: saved | tenant={license_id} settings={status.get('settings')}")
    return jsonify(status), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/instagram-disconnect", methods=["POST"])
def woocommerce_instagram_disconnect(license_id):
    tenant_row, err = _store_call(license_id, "instagram-disconnect", "InstagramDisconnect")
    if err:
        return err
    from routes import instagram_connect
    if not instagram_connect.disconnect(tenant_row):
        return jsonify({"error": "Instagram couldn't be disconnected. Please try again."}), 502
    logger.info(f"InstagramDisconnect: disconnected | tenant={license_id}")
    return jsonify(instagram_connect.status(tenant_row)), 200


_WA_UNAVAILABLE = "WhatsApp isn't available for your store yet. Contact MiraQ support to turn it on."


@webhook_bp.route("/webhooks/woocommerce/<license_id>/whatsapp", methods=["GET"])
def woocommerce_whatsapp_status(license_id):
    tenant_row, err = _store_call(license_id, "whatsapp-status", "WhatsAppStatus")
    if err:
        return err
    from routes import whatsapp_connect
    return jsonify(whatsapp_connect.status(tenant_row)), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/whatsapp-start", methods=["POST"])
def woocommerce_whatsapp_start(license_id):
    tenant_row, err = _store_call(license_id, "whatsapp-start", "WhatsAppStart")
    if err:
        return err
    from routes import whatsapp_connect
    if not whatsapp_connect.is_offered(tenant_row):
        return jsonify({"error": _WA_UNAVAILABLE}), 404
    url = whatsapp_connect.start(tenant_row)
    if not url:
        return jsonify({"error": "WhatsApp can't be connected right now. Please try again later."}), 502
    return jsonify({"connect_url": url}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/whatsapp-settings", methods=["POST"])
def woocommerce_whatsapp_settings(license_id):
    tenant_row, err = _store_call(license_id, "whatsapp-settings", "WhatsAppSettings")
    if err:
        return err
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "malformed payload"}), 400
    from routes import whatsapp_connect
    if not whatsapp_connect.update_settings(tenant_row, payload):
        return jsonify({"error": "WhatsApp isn't connected."}), 404
    status = whatsapp_connect.status(tenant_row)
    logger.info(f"WhatsAppSettings: saved | tenant={license_id} settings={status.get('settings')}")
    return jsonify(status), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/whatsapp-disconnect", methods=["POST"])
def woocommerce_whatsapp_disconnect(license_id):
    tenant_row, err = _store_call(license_id, "whatsapp-disconnect", "WhatsAppDisconnect")
    if err:
        return err
    from routes import whatsapp_connect
    if not whatsapp_connect.disconnect(tenant_row):
        return jsonify({"error": "WhatsApp couldn't be disconnected. Please try again."}), 502
    logger.info(f"WhatsAppDisconnect: disconnected | tenant={license_id}")
    return jsonify(whatsapp_connect.status(tenant_row)), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-sign-in", methods=["POST"])
def woocommerce_channel_sign_in(license_id):
    tenant_row, err = _store_call(license_id, "channel-sign-in", "ChannelSignIn")
    if err:
        return err
    from sqlalchemy.orm.attributes import flag_modified
    body = request.get_json(silent=True)
    supports = body.get("supports") if isinstance(body, dict) else None
    known = ("channel_sign_in", "channel_cart", "channel_admin")
    wanted = ({name: name in supports for name in known} if isinstance(supports, list)
              else {"channel_sign_in": True})
    features = dict(tenant_row.features or {})
    changed = {k: v for k, v in wanted.items() if bool(features.get(k)) != v}
    if changed:
        features.update(changed)
        tenant_row.features = features
        flag_modified(tenant_row, "features")
        db.session.commit()
        logger.info(f"ChannelSignIn: chat features {changed} | tenant={license_id}")
    return jsonify({"success": True}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-link", methods=["POST"])
def woocommerce_channel_link(license_id):
    tenant_row, err = _store_call(license_id, "channel-link", "ChannelLink")
    if err:
        return err
    payload = request.get_json(silent=True)
    state = str((payload or {}).get("state") or "").strip() if isinstance(payload, dict) else ""
    token = str((payload or {}).get("token") or "").strip() if isinstance(payload, dict) else ""
    if not state or not token:
        return jsonify({"error": "malformed payload"}), 400

    import channel_link as cl
    import identity
    from store_registry import bind_tenant_db
    from routes.channel_link import notify_signed_in

    expired = "This sign-in link has expired or was already used. Go back to the chat and ask again."
    named = cl.tenant_from_state(state)
    if named is None or str(named.tenant_id) != str(tenant_row.tenant_id):
        logger.warning(f"ChannelLink: state is for another store | tenant={license_id}")
        return jsonify({"error": expired}), 400

    claims = identity.verify_channel_token(
        token, license_id=tenant_row.license_id, public_key=site_key.public_key_for(tenant_row))
    if claims is None:
        logger.warning(f"ChannelLink: chat token refused | tenant={license_id}")
        return jsonify({"error": "The store couldn't confirm your account. Please try again."}), 400

    bind_tenant_db(tenant_row)
    cl.ensure_tables(tenant_row)
    row = cl.consume_request(state)
    if row is None:
        return jsonify({"error": expired}), 410

    link = cl.save_link(row.channel, row.channel_user_id, claims["customer_id"], claims["email"],
                        link_token=token, expires_at=claims["expires_at"])
    sent = notify_signed_in(tenant_row, row, link)
    logger.info(f"ChannelLink: {row.channel} chat linked | tenant={license_id} | message_sent={sent}")
    return jsonify({"success": True, "channel": row.channel}), 200


# ── Bot replies (the plugin's Bot replies tab) ───────────────────────────────

def _remember_store_timezone(tenant_row, value) -> None:
    """The plugin sends its site time zone (?tz= on GETs, "timezone" in a
    save) so edit times show in it; saved when new."""
    import store_timezone
    if not store_timezone.remember(tenant_row, value):
        return
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"store time zone not saved | tenant={tenant_row.tenant_id} | {type(e).__name__}: {e}")


@webhook_bp.route("/webhooks/woocommerce/<license_id>/replies", methods=["GET"])
def woocommerce_replies(license_id):
    tenant_row, err = _store_call(license_id, "replies-list", "RepliesList")
    if err:
        return err
    import reply_texts
    _remember_store_timezone(tenant_row, request.args.get("tz"))
    return jsonify(reply_texts.admin_payload(tenant_row.features)), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/replies", methods=["POST"])
def woocommerce_replies_save(license_id):
    tenant_row, err = _store_call(license_id, "replies-save", "RepliesSave")
    if err:
        return err
    import reply_texts
    payload = request.get_json(silent=True)
    edits = payload.get("replies") if isinstance(payload, dict) else None
    if not isinstance(edits, dict):
        return jsonify({"error": "malformed payload"}), 400
    import store_timezone
    store_timezone.remember(tenant_row, payload.get("timezone"))
    who = reply_texts.editor(payload.get("editor") if isinstance(payload.get("editor"), str) else "",
                             "wordpress")
    try:
        errors = reply_texts.validate(edits)[1]
        if errors:
            return jsonify({"error": "Some messages couldn't be saved. Fix the ones marked and save again.",
                            "errors": errors}), 400
        notices = reply_texts.notices(edits, tenant_row.features, payload.get("confirmed"))
        if notices:
            return jsonify({"error": reply_texts.NOTICE_TEXT, "notices": notices}), 409
        reply_texts.apply_to_tenant(tenant_row, edits, who)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error(f"RepliesSave: failed | tenant={license_id} | {type(e).__name__}: {e}")
        return jsonify({"error": "MiraQ couldn't save your messages right now. Try again in a minute."}), 503
    logger.info(f"RepliesSave: saved | tenant={license_id} changed={sorted(edits)} "
                f"edited_total={len(reply_texts.overrides_from(tenant_row.features))}")
    return jsonify(reply_texts.admin_payload(tenant_row.features)), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/replies-csv", methods=["GET"])
def woocommerce_replies_csv(license_id):
    tenant_row, err = _store_call(license_id, "replies-csv", "RepliesCsv")
    if err:
        return err
    import reply_csv
    _remember_store_timezone(tenant_row, request.args.get("tz"))
    return jsonify({"filename": reply_csv.FILENAME, "content": reply_csv.build(tenant_row.features)}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/replies-csv-check", methods=["POST"])
def woocommerce_replies_csv_check(license_id):
    import reply_csv
    if (request.content_length or 0) > reply_csv.MAX_BYTES * 4 // 3 + 64 * 1024:
        return jsonify({"error": "The file can be up to 1 MB."}), 413
    tenant_row, err = _store_call(license_id, "replies-csv-check", "RepliesCsvCheck")
    if err:
        return err
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("content_b64"), str):
        return jsonify({"error": "malformed payload"}), 400
    import base64
    import binascii
    try:
        data = base64.b64decode(payload["content_b64"], validate=True)
    except (binascii.Error, ValueError):
        return jsonify({"error": "malformed payload"}), 400
    try:
        editor = payload.get("editor")
        result = reply_csv.check_upload(data, tenant_row.features, editor if isinstance(editor, str) else "")
    except reply_csv.CsvError as e:
        logger.info(f"RepliesCsvCheck: refused | tenant={license_id} | {e}")
        return jsonify({"error": str(e)}), 400
    logger.info(f"RepliesCsvCheck: read | tenant={license_id} changed={result['changed']} "
                f"problems={len(result['problems'])}")
    return jsonify(result), 200


# ── WhatsApp store admins (channel_admin.py) ─────────────────────────────────

_ADMIN_LINK_EXPIRED = "This link has expired or was already used. Go back to WhatsApp and send admin again."


def _admin_state_for(tenant_row, state: str) -> bool:
    import channel_admin
    named = channel_admin.tenant_from_state(state)
    return named is not None and str(named.tenant_id) == str(tenant_row.tenant_id)


def _bind_admin_tables(tenant_row) -> None:
    import channel_admin
    from store_registry import bind_tenant_db
    bind_tenant_db(tenant_row)
    channel_admin.ensure_tables(tenant_row)


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-admin-request", methods=["GET"])
def woocommerce_channel_admin_request(license_id):
    tenant_row, err = _store_call(license_id, "channel-admin-request", "ChannelAdminRequest")
    if err:
        return err
    import channel_admin
    state = (request.args.get("s") or "").strip()
    if not _admin_state_for(tenant_row, state):
        return jsonify({"error": _ADMIN_LINK_EXPIRED}), 410
    _bind_admin_tables(tenant_row)
    row = channel_admin.pending_request(state)
    if row is None:
        return jsonify({"error": _ADMIN_LINK_EXPIRED}), 410
    return jsonify({"number": channel_admin.mask_number(row.channel_user_id),
                    "store": channel_admin.store_display_name(tenant_row)}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-admin-link", methods=["POST"])
def woocommerce_channel_admin_link(license_id):
    tenant_row, err = _store_call(license_id, "channel-admin-link", "ChannelAdminLink")
    if err:
        return err
    import channel_admin
    payload = request.get_json(silent=True)
    state = str(payload.get("state") or "").strip() if isinstance(payload, dict) else ""
    name = str(payload.get("name") or "").strip()[:255] if isinstance(payload, dict) else ""
    if not state:
        return jsonify({"error": "malformed payload"}), 400
    if not _admin_state_for(tenant_row, state):
        return jsonify({"error": _ADMIN_LINK_EXPIRED}), 410
    _bind_admin_tables(tenant_row)
    row = channel_admin.consume_request(state)
    if row is None:
        return jsonify({"error": _ADMIN_LINK_EXPIRED}), 410
    channel_admin.link_admin(row.channel, row.channel_user_id, name)
    import whatsapp_push
    sent = channel_admin.notify_linked(tenant_row, row.channel_user_id)
    logger.info(f"ChannelAdminLink: linked | tenant={license_id} | {row.channel} | message_sent={sent}")
    return jsonify({
        "number": channel_admin.mask_number(row.channel_user_id),
        "notified": sent,
        "chat_url": whatsapp_push.chat_url(whatsapp_push.connection(tenant_row)),
    }), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-admins", methods=["GET"])
def woocommerce_channel_admins(license_id):
    tenant_row, err = _store_call(license_id, "channel-admins-list", "ChannelAdminsList")
    if err:
        return err
    import channel_admin
    _bind_admin_tables(tenant_row)
    return jsonify({"admins": channel_admin.list_admins()}), 200


@webhook_bp.route("/webhooks/woocommerce/<license_id>/channel-admins-remove", methods=["POST"])
def woocommerce_channel_admins_remove(license_id):
    tenant_row, err = _store_call(license_id, "channel-admins-remove", "ChannelAdminsRemove")
    if err:
        return err
    import channel_admin
    payload = request.get_json(silent=True)
    admin_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(admin_id, str):
        return jsonify({"error": "malformed payload"}), 400
    _bind_admin_tables(tenant_row)
    if not channel_admin.remove_admin(admin_id):
        return jsonify({"error": "not found"}), 404
    logger.info(f"ChannelAdminsRemove: removed | tenant={license_id}")
    return jsonify({"admins": channel_admin.list_admins()}), 200
