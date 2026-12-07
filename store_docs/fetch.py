"""
store_docs/fetch.py — read a WordPress store's Store Info pages from its
plugin (GET miraq/v1/store-docs), parse them and save them.

When:
  * right after the plugin's signed docs-push (Store Info saved, or a chosen
    page edited) — routes/webhook_routes.py
  * once a day per store, from the RefreshScheduler sweep (the fallback for a
    lost push, and how stores that never touch the tab get WooCommerce's
    default Refund and Returns page)

Only pages whose modified date changed are parsed again; a page picked for
two kinds is parsed once. Pages the plugin no longer sends (unpicked,
unpublished) are removed. The last check time is kept on the control-plane
row as tenants.features["store_docs"] so the sweep knows when to come back.

Non-fatal: on any failure the stored documents stay as they were and the
next sweep tries again. A plugin without the Store Info tab answers 404;
that just records the check, so it isn't retried every tick.

Stores on a custom-distribution Shopify app get the same daily refresh; their
pages and policies are read by store_docs/shopify_fetch.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List

from chat_logger import get_logger
from store_docs.parse import parse_page
from store_docs.storage import KINDS, load_documents, replace_documents

logger = get_logger("miraq_chat")

REFRESH_INTERVAL = timedelta(hours=24)
MAX_RESPONSE_BYTES = 2_000_000
FEATURE_KEY = "store_docs"


def _eligible(tenant) -> bool:
    return (tenant.ecommerce_backend or "woocommerce") == "woocommerce" and bool(tenant.wp_base_url)


def _shopify_eligible(tenant) -> bool:
    """A store on a custom-distribution Shopify app (the public app doesn't
    offer Store Info yet)."""
    if getattr(tenant, "ecommerce_backend", None) != "shopify" or not getattr(tenant, "shopify_domain", None):
        return False
    try:
        from shopify_apps import app_for_shop
        return bool(app_for_shop(tenant.shopify_domain).custom)
    except Exception:
        return False


def is_store_docs_stale(tenant) -> bool:
    if not (_eligible(tenant) or _shopify_eligible(tenant)):
        return False
    checked = ((tenant.features or {}).get(FEATURE_KEY) or {}).get("checked_at")
    if not checked:
        return True
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(checked) >= REFRESH_INTERVAL
    except ValueError:
        return True


def _mark_checked(tenant, kinds: List[str]) -> None:
    from models import db
    features = dict(tenant.features or {})
    features[FEATURE_KEY] = {"checked_at": datetime.now(timezone.utc).isoformat(), "kinds": kinds}
    tenant.features = features
    db.session.commit()


def _valid_pages(data) -> List[dict]:
    pages = data.get("pages") if isinstance(data, dict) else None
    out = []
    for p in pages if isinstance(pages, list) else []:
        if not isinstance(p, dict):
            continue
        kinds = [k for k in (p.get("kinds") or []) if k in KINDS]
        try:
            page_id = int(p.get("id"))
        except (TypeError, ValueError):
            continue
        url = str(p.get("url") or "")
        if not kinds or page_id <= 0 or not url.startswith(("https://", "http://")):
            continue
        out.append({"kinds": kinds, "page_id": page_id, "url": url,
                    "title": str(p.get("title") or "").strip(),
                    "modified_gmt": str(p.get("modified_gmt") or "") or None,
                    "content": str(p.get("content") or "")})
    return out


def build_documents(pages: List[dict], existing: List[dict]) -> List[dict]:
    """One document per kind; reuse the stored parse when the page didn't change."""
    old = {(d["kind"], d["page_id"], d.get("modified_gmt")): d for d in existing}
    parsed: Dict[int, dict] = {}
    docs = []
    for p in pages:
        for kind in p["kinds"]:
            prev = old.get((kind, p["page_id"], p["modified_gmt"])) if p["modified_gmt"] else None
            if prev is not None:
                doc = {**prev, "title": p["title"] or prev.get("title"), "url": p["url"]}
                if prev.get("url") != p["url"]:
                    # A new link alone must still reach the chat: a fresh fetched_at
                    # changes storage.signature(), which rebuilds the routing index.
                    doc.pop("fetched_at", None)
                docs.append(doc)
                continue
            if p["page_id"] not in parsed:
                parsed[p["page_id"]] = parse_page(p["content"], p["title"])
            body = parsed[p["page_id"]]
            docs.append({"kind": kind, "page_id": p["page_id"], "title": p["title"], "url": p["url"],
                         "modified_gmt": p["modified_gmt"], "sections": body["sections"],
                         "faq": body["faq"]})
    return docs


def fetch_and_store_store_docs(tenant, reason: str = "sweep") -> bool:
    """Refresh one store's documents. True when the stored set was updated."""
    if _shopify_eligible(tenant):
        from store_docs.shopify_fetch import fetch_and_store
        return fetch_and_store(tenant, reason=reason)
    if not _eligible(tenant):
        return False
    from http_profiles import send as http_send
    from plugin_routes import NEW_NAMESPACE, plugin_api_base
    from url_guard import GuardedSession
    from widget_branding import _http_state_for

    wp_base = tenant.wp_base_url.rstrip("/")
    url = plugin_api_base(wp_base, NEW_NAMESPACE) + "/store-docs"
    try:
        resp = http_send(GuardedSession(), "GET", url, state=_http_state_for(tenant), timeout=20)
        if resp.status_code == 404:
            logger.info(f"store_docs: plugin has no store-docs route (older plugin) | "
                        f"license_id={tenant.license_id}")
            _mark_checked(tenant, [])
            return False
        resp.raise_for_status()
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise ValueError(f"response too large ({len(resp.content)} bytes)")
        pages = _valid_pages(resp.json())

        docs = build_documents(pages, load_documents(tenant))
        replace_documents(tenant, docs)
        kinds = sorted(d["kind"] for d in docs)
        _mark_checked(tenant, kinds)
        logger.info(
            f"store_docs: updated ({reason}) | license_id={tenant.license_id} | kinds={kinds} | "
            + ", ".join(f"{d['kind']}: {len(d['sections'])} sections/{len(d['faq'])} faq" for d in docs)
        )
        return True
    except Exception as e:
        try:
            from models import db
            db.session.rollback()
        except Exception:
            pass
        logger.warning(f"store_docs: fetch failed ({reason}) | license_id={tenant.license_id} | "
                       f"{type(e).__name__}: {e}")
        return False
