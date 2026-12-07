"""
Tests for the Shopify admin's Human support section
(GET/POST /shopify/admin/support in routes/shopify_admin.py), which sets the
WhatsApp handoff number the same way the WordPress Support tab does.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest routes/tests/test_shopify_support.py
"""

import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask

import handoff_settings


class _Tenant:
    def __init__(self):
        self.shopify_domain = "tiles.myshopify.com"
        self.status = "active"
        self.features = {"store_docs": {"checked_at": "now"}}


def _client(sa):
    app = Flask(__name__)
    app.register_blueprint(sa.shopify_admin_bp)
    return app.test_client()


@pytest.fixture()
def tenant():
    return _Tenant()


@pytest.fixture()
def admin(tenant, monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    monkeypatch.setattr(sa, "_handoff_tenant", lambda shop: (tenant, None))
    commits = []
    monkeypatch.setattr(sa, "_commit_tenant", lambda: commits.append(True))
    client = _client(sa)
    client.commits = commits
    return client


def test_get_when_nothing_is_set(admin):
    r = admin.get("/shopify/admin/support")
    assert r.status_code == 200
    assert r.get_json() == {"enabled": False, "whatsapp_phone": "", "prefill": "",
                            "prefill_max": 200, "link": None}


def test_save_stores_the_same_shape_as_wordpress(admin, tenant):
    r = admin.post("/shopify/admin/support",
                   json={"enabled": True, "whatsapp_phone": "+91 98765 43210", "prefill": "Hi, I need help"})
    body = r.get_json()
    assert r.status_code == 200 and admin.commits == [True]
    assert tenant.features["handoff"] == {"enabled": True, "whatsapp_phone": "919876543210",
                                          "prefill": "Hi, I need help"}
    assert tenant.features["store_docs"] == {"checked_at": "now"}   # other features untouched
    assert body["link"] == "https://api.whatsapp.com/send?phone=919876543210&text=Hi%2C%20I%20need%20help"
    assert handoff_settings.from_features(tenant.features).usable


def test_saved_settings_reach_the_chat_link(admin, tenant):
    admin.post("/shopify/admin/support", json={"enabled": True, "whatsapp_phone": "919876543210", "prefill": ""})
    s = handoff_settings.from_features(tenant.features)
    from handlers.handoff_handler import build_whatsapp_link
    assert build_whatsapp_link(s.whatsapp_phone, s.prefill) == "https://api.whatsapp.com/send?phone=919876543210"


@pytest.mark.parametrize("phone", ["09876543210", "12345", "1234567890123456"])
def test_bad_number_is_refused_and_nothing_saved(admin, tenant, phone):
    r = admin.post("/shopify/admin/support", json={"enabled": True, "whatsapp_phone": phone, "prefill": ""})
    assert r.status_code == 400 and "international format" in r.get_json()["error"]
    assert "handoff" not in tenant.features and admin.commits == []


def test_turning_on_without_a_number_is_refused(admin, tenant):
    r = admin.post("/shopify/admin/support", json={"enabled": True, "whatsapp_phone": "", "prefill": ""})
    assert r.status_code == 400 and "Add a WhatsApp number" in r.get_json()["error"]
    assert "handoff" not in tenant.features


def test_switching_off_keeps_the_number(admin, tenant):
    admin.post("/shopify/admin/support", json={"enabled": True, "whatsapp_phone": "919876543210", "prefill": ""})
    r = admin.post("/shopify/admin/support", json={"enabled": False, "whatsapp_phone": "919876543210", "prefill": ""})
    assert r.status_code == 200 and r.get_json()["link"] is None
    assert tenant.features["handoff"]["whatsapp_phone"] == "919876543210"
    assert not handoff_settings.from_features(tenant.features).usable


def test_long_prefill_is_cut_to_200(admin, tenant):
    admin.post("/shopify/admin/support", json={"enabled": True, "whatsapp_phone": "919876543210", "prefill": "x" * 300})
    assert len(tenant.features["handoff"]["prefill"]) == 200


def test_malformed_body(admin):
    assert admin.post("/shopify/admin/support", json=["x"]).status_code == 400


def test_failed_write_is_reported(admin, monkeypatch):
    import routes.shopify_admin as sa

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(sa, "_commit_tenant", boom)
    monkeypatch.setattr(sa.db.session, "rollback", lambda: None)
    r = admin.post("/shopify/admin/support", json={"enabled": False, "whatsapp_phone": "", "prefill": ""})
    assert r.status_code == 503


def test_public_app_gets_no_support_section(monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "app_for_shop", lambda shop: type("A", (), {"custom": False})())
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    c = _client(sa)
    assert c.get("/shopify/admin/support").status_code == 404
    assert c.post("/shopify/admin/support", json={"enabled": False}).status_code == 404
    assert sa._handoff_offered("tiles.myshopify.com") is False


def test_archived_store_is_refused(monkeypatch):
    import routes.shopify_admin as sa
    archived = _Tenant()
    archived.status = "archived"
    monkeypatch.setattr(sa, "app_for_shop", lambda shop: type("A", (), {"custom": True})())

    class _Query:
        def filter_by(self, **kw):
            return self

        def first(self):
            return archived

    monkeypatch.setattr(sa, "Tenant", type("T", (), {"query": _Query()}))
    with Flask(__name__).app_context():
        tenant, err = sa._handoff_tenant("tiles.myshopify.com")
    assert tenant is None and err[1] == 404
