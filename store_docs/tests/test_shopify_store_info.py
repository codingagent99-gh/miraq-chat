"""
Tests for Store Info on custom-distribution Shopify apps
(store_docs/shopify_fetch.py and the /shopify/admin/store-info + documents
routes). Shopify's GraphQL API is faked; SQLite stands in for the store's
Postgres database.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest store_docs/tests/test_shopify_store_info.py
"""

import base64
import json
import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask

from store_docs import fetch as fetch_mod
from store_docs import shopify_fetch as sf
from store_docs import storage, uploads
from store_docs.tests.test_store_uploads import WARRANTY, _Registry

REFUND_HTML = ("<h2>Returns</h2><p>You can return unused tiles within 30 days of delivery.</p>"
               "<h2>Refunds</h2><p>Refunds go back to your original payment method within 7 days.</p>")
SHIPPING_HTML = "<h2>Delivery times</h2><p>Orders ship within 2 working days across India.</p>"
FAQ_HTML = ("<h3>Do you have a showroom?</h3><p>Yes, in Pune, open every day 10am to 7pm.</p>"
            "<h3>Can I get samples?</h3><p>Yes, up to five free samples per order.</p>")


class FakeShopify:
    """Answers the three queries shopify_fetch sends."""

    def __init__(self):
        self.policies = {
            "REFUND_POLICY": {"type": "REFUND_POLICY", "title": "Refund policy", "body": REFUND_HTML,
                              "url": "https://checkout.shopify.com/1/policies/11.html?locale=en", "updatedAt": "2026-12-01T10:00:00Z"},
            "SHIPPING_POLICY": {"type": "SHIPPING_POLICY", "title": "Shipping policy", "body": SHIPPING_HTML,
                                "url": "https://checkout.shopify.com/1/policies/12.html?locale=en",
                                "updatedAt": "2026-12-01T10:00:00Z"},
            "PRIVACY_POLICY": {"type": "PRIVACY_POLICY", "title": "Privacy policy", "body": "",
                               "url": "https://checkout.shopify.com/1/policies/13.html?locale=en", "updatedAt": None},
        }
        self.pages = {
            "111111111111": {"id": "gid://shopify/Page/111111111111", "title": "FAQ", "handle": "faq",
                             "isPublished": True, "updatedAt": "2026-12-02T10:00:00Z", "body": FAQ_HTML},
            "222222222222": {"id": "gid://shopify/Page/222222222222", "title": "Old shipping", "handle": "old",
                             "isPublished": False, "updatedAt": "2026-01-01T10:00:00Z", "body": SHIPPING_HTML},
        }
        self.denied = False
        self.calls = []

    def __call__(self, tenant, query, variables=None):
        self.calls.append(query.split("{")[0].split()[-1])
        if self.denied:
            raise sf.NeedsPermission("ACCESS_DENIED")
        if "MiraqStoreInfoPolicies" in query:
            return {"shop": {"primaryDomain": {"url": "https://www.tiles.test"},
                             "shopPolicies": list(self.policies.values())}}
        if "MiraqStoreInfoPages(" in query:
            nodes = [{k: v for k, v in p.items() if k != "body"} for p in self.pages.values()]
            return {"pages": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        if "MiraqStoreInfoPageBodies" in query:
            return {"nodes": [self.pages[i.rsplit("/", 1)[-1]] for i in variables["ids"]
                              if i.rsplit("/", 1)[-1] in self.pages]}
        raise AssertionError(query)


class _Tenant:
    def __init__(self):
        self.db_name = "store_test"
        self.license_id = "L1"
        self.ecommerce_backend = "shopify"
        self.shopify_domain = "tiles.myshopify.com"
        self.wp_base_url = None
        self.features = {}


@pytest.fixture()
def shopify(monkeypatch):
    fake = FakeShopify()
    monkeypatch.setattr(sf, "_gql", fake)
    return fake


@pytest.fixture()
def tenant(monkeypatch):
    from sqlalchemy import create_engine
    import store_registry
    engine = create_engine("sqlite://")
    monkeypatch.setattr(store_registry, "get_engine_registry", lambda: _Registry(engine))
    for mod in (storage, uploads):
        mod._ensured.discard("store_test")
    t = _Tenant()
    # save_choices / _mark_checked commit the control-plane row; there is none here.
    monkeypatch.setattr(sf, "save_choices",
                        lambda tenant, choices: tenant.features.__setitem__(sf.CHOICES_KEY, dict(choices)))
    monkeypatch.setattr(fetch_mod, "_mark_checked",
                        lambda tenant, kinds: tenant.features.__setitem__("store_docs", {"checked_at": "now",
                                                                                         "kinds": kinds}))
    yield t
    for mod in (storage, uploads):
        mod._ensured.discard("store_test")


# ── picks and defaults ───────────────────────────────────────────────────────

def test_returns_and_shipping_preselected_from_policies(shopify, tenant):
    info = sf.sources(tenant)
    assert info["saved"] is False
    # the Privacy policy is empty in this store, so Privacy isn't pre-selected
    assert info["choices"] == {"shipping": "policy:SHIPPING_POLICY", "returns": "policy:REFUND_POLICY",
                               "faq": "", "privacy": ""}
    assert info["warnings"] == {}


def test_privacy_preselected_from_privacy_policy(shopify, tenant):
    shopify.policies["PRIVACY_POLICY"]["body"] = "<h2>What we collect</h2><p>Your name and address for delivery.</p>"
    assert sf.sources(tenant)["choices"]["privacy"] == "policy:PRIVACY_POLICY"
    sf.fetch_and_store(tenant)
    docs = {d["kind"]: d for d in storage.load_documents(tenant)}
    assert docs["privacy"]["url"] == "https://www.tiles.test/policies/privacy-policy"
    assert docs["privacy"]["title"] == "Privacy policy"


def test_empty_policy_is_not_preselected_or_offered(shopify, tenant):
    shopify.policies["SHIPPING_POLICY"]["body"] = "<p> </p>"
    info = sf.sources(tenant)
    assert info["choices"]["shipping"] == ""
    assert [o["value"] for o in info["policies"]] == ["policy:REFUND_POLICY"]   # privacy is empty too


def test_saved_picks_win(shopify, tenant):
    tenant.features[sf.CHOICES_KEY] = {"shipping": "", "returns": "", "faq": "page:111111111111"}
    info = sf.sources(tenant)
    assert info["saved"] is True       # picks saved before Privacy existed: Privacy reads as none
    assert info["choices"] == {"shipping": "", "returns": "", "faq": "page:111111111111", "privacy": ""}


def test_warnings_for_unusable_picks(shopify, tenant):
    tenant.features[sf.CHOICES_KEY] = {"shipping": "page:222222222222", "returns": "policy:PRIVACY_POLICY",
                                       "faq": "page:999"}
    w = sf.sources(tenant)["warnings"]
    assert "isn't published" in w["shipping"]
    assert "no text" in w["returns"]
    assert "no longer exists" in w["faq"]


@pytest.mark.parametrize("value,ok", [("", True), ("policy:REFUND_POLICY", True), ("page:123456789012", True),
                                      ("page:abc", False), ("policy:refund", False), ("https://x", False)])
def test_valid_choice(value, ok):
    assert sf.valid_choice(value) is ok


# ── fetching ─────────────────────────────────────────────────────────────────

def test_collect_policies_and_pages(shopify, tenant):
    tenant.features[sf.CHOICES_KEY] = {"shipping": "policy:REFUND_POLICY", "returns": "policy:REFUND_POLICY",
                                       "faq": "page:111111111111"}
    pages = {tuple(p["kinds"]): p for p in sf.collect_pages(tenant)}
    refund = pages[("shipping", "returns")]                  # one policy picked for two kinds, read once
    assert refund["url"] == "https://www.tiles.test/policies/refund-policy"
    assert refund["title"] == "Refund policy" and refund["modified_gmt"] == "2026-12-01T10:00:00Z"
    faq = pages[("faq",)]
    assert faq["url"] == "https://www.tiles.test/pages/faq"
    assert 0 < faq["page_id"] < 2 ** 31 and faq["page_id"] != refund["page_id"]


def test_unpublished_page_and_empty_policy_are_skipped(shopify, tenant):
    tenant.features[sf.CHOICES_KEY] = {"shipping": "page:222222222222", "returns": "policy:PRIVACY_POLICY",
                                       "faq": ""}
    assert sf.collect_pages(tenant) == []


def test_fetch_and_store_saves_documents(shopify, tenant):
    assert sf.fetch_and_store(tenant, reason="test") is True
    docs = {d["kind"]: d for d in storage.load_documents(tenant)}
    assert set(docs) == {"shipping", "returns"}
    assert docs["returns"]["url"] == "https://www.tiles.test/policies/refund-policy"
    assert any("30 days" in p for s in docs["returns"]["sections"] for p in s["paragraphs"])
    assert tenant.features["store_docs"]["kinds"] == ["returns", "shipping"]


def test_unchanged_policy_is_not_parsed_again(shopify, tenant, monkeypatch):
    sf.fetch_and_store(tenant)
    calls = []
    import store_docs.fetch as f
    real = f.parse_page
    monkeypatch.setattr(f, "parse_page", lambda html, title: calls.append(title) or real(html, title))
    sf.fetch_and_store(tenant)
    assert calls == []
    shopify.policies["SHIPPING_POLICY"]["updatedAt"] = "2026-12-05T09:00:00Z"
    sf.fetch_and_store(tenant)
    assert calls == ["Shipping policy"]


def test_policy_links_point_at_the_storefront(shopify, tenant):
    """Shopify's own policy url is its checkout-hosted copy; the chat links the store's page instead,
    and stored links pick up the new address on the next read even when the policy is unchanged."""
    sf.fetch_and_store(tenant)
    docs = {d["kind"]: d for d in storage.load_documents(tenant)}
    assert docs["shipping"]["url"] == "https://www.tiles.test/policies/shipping-policy"
    assert all("checkout.shopify.com" not in d["url"] for d in docs.values())
    assert sf._policy_url("https://shop.test", "TERMS_OF_SERVICE") == "https://shop.test/policies/terms-of-service"
    old = [dict(d, url="https://checkout.shopify.com/1/policies/12.html") for d in storage.load_documents(tenant)]
    built = fetch_mod.build_documents(sf.collect_pages(tenant), old)
    assert {d["url"] for d in built if d["kind"] == "shipping"} == {"https://www.tiles.test/policies/shipping-policy"}
    shipping = next(d for d in built if d["kind"] == "shipping")
    assert "fetched_at" not in shipping      # stored as new, so the routing index is rebuilt
    same = fetch_mod.build_documents(sf.collect_pages(tenant), storage.load_documents(tenant))
    assert all(d.get("fetched_at") for d in same)   # unchanged link: kept as it was


def test_unpicking_removes_the_document(shopify, tenant):
    sf.fetch_and_store(tenant)
    tenant.features[sf.CHOICES_KEY] = {"shipping": "", "returns": "policy:REFUND_POLICY", "faq": ""}
    sf.fetch_and_store(tenant)
    assert [d["kind"] for d in storage.load_documents(tenant)] == ["returns"]


def test_permission_not_approved_keeps_documents(shopify, tenant):
    sf.fetch_and_store(tenant)
    shopify.denied = True
    assert sf.fetch_and_store(tenant) is False
    assert {d["kind"] for d in storage.load_documents(tenant)} == {"shipping", "returns"}
    with pytest.raises(sf.NeedsPermission):
        sf.sources(tenant)


# ── daily sweep ──────────────────────────────────────────────────────────────

def test_sweep_includes_custom_app_stores_only(shopify, tenant, monkeypatch):
    import shopify_apps
    custom = {"value": True}
    monkeypatch.setattr(shopify_apps, "app_for_shop",
                        lambda shop: type("A", (), {"custom": custom["value"]})())
    assert fetch_mod.is_store_docs_stale(tenant) is True
    assert fetch_mod.fetch_and_store_store_docs(tenant, reason="sweep") is True
    assert {d["kind"] for d in storage.load_documents(tenant)} == {"shipping", "returns"}
    custom["value"] = False                                           # public app: not offered
    assert fetch_mod.is_store_docs_stale(tenant) is False
    assert fetch_mod.fetch_and_store_store_docs(tenant) is False


# ── admin routes ─────────────────────────────────────────────────────────────

@pytest.fixture()
def admin(shopify, tenant, monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    monkeypatch.setattr(sa, "_docs_tenant", lambda shop: (tenant, None))
    refreshed = []
    monkeypatch.setattr(sa, "_refresh_routing", lambda t: refreshed.append(t.db_name))
    app = Flask(__name__)
    app.register_blueprint(sa.shopify_admin_bp)
    client = app.test_client()
    client.refreshed = refreshed
    return client


def test_route_store_info_get_and_save(admin, tenant):
    r = admin.get("/shopify/admin/store-info")
    assert r.status_code == 200 and r.get_json()["choices"]["returns"] == "policy:REFUND_POLICY"
    r = admin.post("/shopify/admin/store-info",
                   json={"shipping": "policy:SHIPPING_POLICY", "returns": "policy:REFUND_POLICY",
                         "faq": "page:111111111111", "privacy": ""})
    body = r.get_json()
    assert r.status_code == 200 and body["saved"] is True and body["choices"]["faq"] == "page:111111111111"
    assert {d["kind"] for d in storage.load_documents(tenant)} == {"shipping", "returns", "faq"}
    assert admin.refreshed == ["store_test"]


def test_route_save_rejects_bad_values(admin):
    r = admin.post("/shopify/admin/store-info", json={"shipping": "https://evil", "returns": "", "faq": ""})
    assert r.status_code == 400


def test_route_refresh_reads_again(admin, shopify, tenant):
    admin.post("/shopify/admin/store-info/refresh")
    shopify.policies["REFUND_POLICY"]["body"] = "<h2>Returns</h2><p>Now 45 days.</p>"
    shopify.policies["REFUND_POLICY"]["updatedAt"] = "2026-12-06T10:00:00Z"
    r = admin.post("/shopify/admin/store-info/refresh")
    assert r.status_code == 200 and r.get_json()["checked_at"]
    returns = next(d for d in storage.load_documents(tenant) if d["kind"] == "returns")
    assert returns["sections"][0]["paragraphs"] == ["Now 45 days."]
    assert admin.refreshed == ["store_test", "store_test"]


def test_route_needs_permission(admin, shopify):
    shopify.denied = True
    assert admin.get("/shopify/admin/store-info").get_json() == {"needs_permission": True}


def test_route_documents_upload_list_delete(admin):
    body = {"filename": "warranty.docx", "title": "", "content_b64": base64.b64encode(WARRANTY).decode()}
    r = admin.post("/shopify/admin/documents", json=body)
    data = r.get_json()
    assert r.status_code == 200 and data["document"]["title"] == "Tile Warranty"
    assert [d["filename"] for d in data["documents"]] == ["warranty.docx"]
    assert admin.get("/shopify/admin/documents").get_json()["usage"]["files"] == 1
    r = admin.post("/shopify/admin/documents/delete", json={"id": data["document"]["id"]})
    assert r.status_code == 200 and r.get_json()["documents"] == []
    assert admin.refreshed == ["store_test", "store_test"]


def test_route_documents_refusal_message(admin):
    body = {"filename": "notes.pdf", "content_b64": base64.b64encode(WARRANTY).decode()}
    r = admin.post("/shopify/admin/documents", json=body)
    assert r.status_code == 400 and "Only Word documents" in r.get_json()["error"]


def test_public_app_gets_no_store_info(monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "app_for_shop", lambda shop: type("A", (), {"custom": False})())
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    app = Flask(__name__)
    app.register_blueprint(sa.shopify_admin_bp)
    c = app.test_client()
    assert c.get("/shopify/admin/store-info").status_code == 404
    assert c.get("/shopify/admin/documents").status_code == 404
    assert sa._store_docs_offered("tiles.myshopify.com") is False
