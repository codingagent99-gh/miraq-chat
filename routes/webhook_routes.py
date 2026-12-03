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
        return jsonify({"status": "ok"}), 200
    return jsonify({"status": "not updated"}), 502
