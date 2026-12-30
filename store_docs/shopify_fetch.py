"""
store_docs/shopify_fetch.py — Store Info (Shipping / Returns & Refunds / FAQ / Privacy)
for stores on a custom-distribution Shopify app: the Shopify counterpart of
store_docs/fetch.py, which reads WordPress pages through the plugin.

What a store can pick for each kind (routes/shopify_admin.py, Store Info
section of the admin page):
  * one of its Shopify policies (Settings → Policies) — "policy:REFUND_POLICY"
  * one of its Online Store pages                        — "page:<numeric id>"
  * nothing                                              — ""

Until the store saves its picks, Returns uses the Refund policy, Shipping the
Shipping policy and Privacy the Privacy policy, when those have text (like
WordPress pre-selecting WooCommerce's returns page and the site's privacy page). The picks live on the control-plane row as
tenants.features["store_docs_choices"]; features["store_docs"] keeps the last
check time, as for WordPress.

The chosen content is parsed with the same parser as WordPress pages and saved
as the same store_documents rows, so routing, quoting and links don't care
which platform it came from. A policy with no text or an unpublished page is
skipped (the chat says it doesn't have that information), as WordPress skips
a draft.

When: when the merchant saves the section or clicks Refresh, and once a day
from the RefreshScheduler sweep (Shopify has no webhook for page or policy
edits). Non-fatal: on failure the stored documents stay as they were.

Scopes: read_legal_policies (policies), read_online_store_pages (pages). A
store that hasn't approved them yet gets needs_permission instead of a list.
"""

from __future__ import annotations

import re
import zlib
from typing import Dict, List, Optional, Tuple

from chat_logger import get_logger
from store_docs.storage import KINDS

logger = get_logger("miraq_chat")

CHOICES_KEY = "store_docs_choices"
DEFAULT_POLICY = {"returns": "REFUND_POLICY", "shipping": "SHIPPING_POLICY", "privacy": "PRIVACY_POLICY"}
_MAX_PAGES = 1000           # pages offered in the picker (4 requests of 250)

_POLICIES_QUERY = """
query MiraqStoreInfoPolicies {
  shop {
    primaryDomain { url }
    shopPolicies { type title body url updatedAt }
  }
}"""

_PAGES_QUERY = """
query MiraqStoreInfoPages($after: String) {
  pages(first: 250, after: $after, sortKey: TITLE) {
    nodes { id title handle isPublished updatedAt }
    pageInfo { hasNextPage endCursor }
  }
}"""

_PAGE_BODIES_QUERY = """
query MiraqStoreInfoPageBodies($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Page { id title handle body isPublished updatedAt }
  }
}"""

_POLICY_LABELS = {
    "REFUND_POLICY": "Refund policy",
    "SHIPPING_POLICY": "Shipping policy",
    "PRIVACY_POLICY": "Privacy policy",
    "TERMS_OF_SERVICE": "Terms of service",
    "TERMS_OF_SALE": "Terms of sale",
    "CONTACT_INFORMATION": "Contact information",
    "LEGAL_NOTICE": "Legal notice",
    "SUBSCRIPTION_POLICY": "Cancellation policy",
}


class NeedsPermission(Exception):
    """The store hasn't approved the scope this needs yet."""


# ── Shopify access ───────────────────────────────────────────────────────────

def _access_token(tenant) -> str:
    """A usable Admin API token: the stored one while it has time left, else
    the store's loader refreshes it (store_loader/shopify_token_manager.py)."""
    from models import db
    from models.shopify_token import ShopifyToken
    row = db.session.get(ShopifyToken, tenant.shopify_domain)
    if row is not None and not row.last_error and row.seconds_until_expiry > 300:
        return row.access_token
    from store_registry import get_tenant_registry
    return get_tenant_registry().get_loader(tenant)._get_shopify_token()


def _gql(tenant, query: str, variables: Optional[dict] = None) -> dict:
    import requests
    from app_config import SHOPIFY_API_VERSION
    resp = requests.post(
        f"https://{tenant.shopify_domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
        json={"query": query, "variables": variables or {}},
        headers={"Content-Type": "application/json", "X-Shopify-Access-Token": _access_token(tenant)},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    errors = data.get("errors") or []
    if any(((e.get("extensions") or {}).get("code") == "ACCESS_DENIED") for e in errors if isinstance(e, dict)):
        raise NeedsPermission(str(errors)[:300])
    if errors:
        raise ValueError(f"Shopify GraphQL errors: {str(errors)[:300]}")
    return data.get("data") or {}


# ── choices ──────────────────────────────────────────────────────────────────

def _text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def saved_choices(tenant) -> Optional[Dict[str, str]]:
    raw = (tenant.features or {}).get(CHOICES_KEY)
    if not isinstance(raw, dict):
        return None
    return {k: str(raw.get(k) or "") for k in KINDS}


def effective_choices(tenant, policies: Dict[str, dict]) -> Tuple[Dict[str, str], bool]:
    """(choices, saved). Unsaved: Returns/Shipping/Privacy default to the
    matching Shopify policy when it has text."""
    saved = saved_choices(tenant)
    if saved is not None:
        return saved, True
    out = {k: "" for k in KINDS}
    for kind, ptype in DEFAULT_POLICY.items():
        p = policies.get(ptype)
        if p and _text_of(p.get("body") or ""):
            out[kind] = f"policy:{ptype}"
    return out, False


def valid_choice(value: str) -> bool:
    return value == "" or bool(re.fullmatch(r"policy:[A-Z_]{3,40}|page:\d{1,20}", value or ""))


def save_choices(tenant, choices: Dict[str, str]) -> None:
    from models import db
    import tenant_features
    features = tenant_features.current(tenant)
    features[CHOICES_KEY] = {k: choices.get(k, "") for k in KINDS}
    tenant.features = features
    db.session.commit()


# ── reading the store's policies and pages ──────────────────────────────────

def _policies(tenant) -> Tuple[Dict[str, dict], str]:
    """({type: policy}, primary domain url)."""
    shop = _gql(tenant, _POLICIES_QUERY).get("shop") or {}
    domain = ((shop.get("primaryDomain") or {}).get("url") or f"https://{tenant.shopify_domain}").rstrip("/")
    policies = {p["type"]: p for p in (shop.get("shopPolicies") or []) if isinstance(p, dict) and p.get("type")}
    return policies, domain


def _policy_url(domain: str, policy_type: str) -> str:
    """The policy on the store's own site, e.g. <domain>/policies/privacy-policy.

    Not the policy's `url` from the Admin API: that is Shopify's hosted copy on
    checkout.shopify.com, which takes the shopper off the store. Every store
    serves its policies at /policies/<type in lower case, dashes>.
    """
    return f"{domain}/policies/{policy_type.lower().replace('_', '-')}"


def _pages(tenant) -> List[dict]:
    out, after = [], None
    while len(out) < _MAX_PAGES:
        conn = _gql(tenant, _PAGES_QUERY, {"after": after}).get("pages") or {}
        out.extend(n for n in conn.get("nodes") or [] if isinstance(n, dict))
        info = conn.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        after = info.get("endCursor")
    return out


def _page_number(gid: str) -> str:
    return str(gid or "").rsplit("/", 1)[-1]


def sources(tenant) -> dict:
    """Everything the Store Info section shows: the options, the current picks,
    and a warning per kind. Raises NeedsPermission."""
    policies, _domain = _policies(tenant)
    pages = _pages(tenant)
    choices, saved = effective_choices(tenant, policies)

    policy_opts = [{"value": f"policy:{t}", "label": _POLICY_LABELS.get(t, p.get("title") or t),
                    "usable": bool(_text_of(p.get("body") or ""))}
                   for t, p in policies.items()]
    policy_opts.sort(key=lambda o: list(_POLICY_LABELS).index(o["value"][7:])
                     if o["value"][7:] in _POLICY_LABELS else 99)
    page_opts = [{"value": f"page:{_page_number(p.get('id'))}", "label": p.get("title") or "(untitled)",
                  "usable": bool(p.get("isPublished"))} for p in pages]

    known = {o["value"]: o for o in policy_opts + page_opts}
    warnings = {}
    for kind, value in choices.items():
        if not value:
            continue
        opt = known.get(value)
        if opt is None:
            warnings[kind] = ("This policy is empty, so the chat can't use it." if value.startswith("policy:")
                              else "This page no longer exists. Pick another one.")
        elif not opt["usable"]:
            warnings[kind] = ("This policy has no text, so the chat can't use it."
                              if value.startswith("policy:")
                              else "This page isn't published, so the chat can't use it.")
    return {"choices": choices, "saved": saved, "warnings": warnings,
            "policies": [o for o in policy_opts if o["usable"] or o["value"] in choices.values()],
            "pages": page_opts}


# ── fetching and saving ──────────────────────────────────────────────────────

def _surrogate_id(source: str) -> int:
    """store_documents.page_id is a 32-bit integer; Shopify ids are larger, so
    keep a stable number derived from the source instead (it is only used to
    tell documents apart and spot changes)."""
    return (zlib.crc32(source.encode("utf-8")) & 0x7FFFFFFF) or 1


def collect_pages(tenant) -> List[dict]:
    """The chosen policies/pages in the shape store_docs.fetch.build_documents
    takes. Raises NeedsPermission."""
    policies, domain = _policies(tenant)
    choices, _saved = effective_choices(tenant, policies)
    by_source: Dict[str, List[str]] = {}
    for kind in KINDS:
        if choices.get(kind):
            by_source.setdefault(choices[kind], []).append(kind)
    if not by_source:
        return []

    page_ids = [f"gid://shopify/Page/{s[5:]}" for s in by_source if s.startswith("page:")]
    page_nodes = {}
    if page_ids:
        for n in _gql(tenant, _PAGE_BODIES_QUERY, {"ids": page_ids}).get("nodes") or []:
            if isinstance(n, dict) and n.get("id"):
                page_nodes[f"page:{_page_number(n['id'])}"] = n

    out = []
    for source, kinds in by_source.items():
        if source.startswith("policy:"):
            p = policies.get(source[7:])
            if not p or not _text_of(p.get("body") or ""):
                continue
            out.append({"kinds": kinds, "page_id": _surrogate_id(source), "url": _policy_url(domain, source[7:]),
                        "title": _POLICY_LABELS.get(source[7:], p.get("title") or ""),
                        "modified_gmt": p.get("updatedAt") or None, "content": p.get("body") or ""})
        else:
            n = page_nodes.get(source)
            if not n or not n.get("isPublished") or not _text_of(n.get("body") or ""):
                continue
            out.append({"kinds": kinds, "page_id": _surrogate_id(source),
                        "url": f"{domain}/pages/{n.get('handle')}", "title": n.get("title") or "",
                        "modified_gmt": n.get("updatedAt") or None, "content": n.get("body") or ""})
    return out


def fetch_and_store(tenant, reason: str = "sweep") -> bool:
    """Refresh one store's Store Info documents. True when the stored set was updated."""
    from store_docs.fetch import _mark_checked, build_documents
    from store_docs.storage import load_documents, replace_documents
    try:
        pages = collect_pages(tenant)
        docs = build_documents(pages, load_documents(tenant))
        replace_documents(tenant, docs)
        kinds = sorted(d["kind"] for d in docs)
        _mark_checked(tenant, kinds)
        logger.info(f"store_docs: updated ({reason}, shopify) | shop={tenant.shopify_domain} | kinds={kinds}")
        return True
    except NeedsPermission as e:
        _mark_checked(tenant, [])          # don't retry every tick; the next approval + Save fetches
        logger.info(f"store_docs: shopify permission not approved yet ({reason}) | "
                    f"shop={tenant.shopify_domain} | {e}")
        return False
    except Exception as e:
        try:
            from models import db
            db.session.rollback()
        except Exception:
            pass
        logger.warning(f"store_docs: shopify fetch failed ({reason}) | shop={tenant.shopify_domain} | "
                       f"{type(e).__name__}: {e}")
        return False
