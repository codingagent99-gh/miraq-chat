"""
Tests for the Bot replies admin routes: the Shopify app's
GET/POST /shopify/admin/replies (routes/shopify_admin.py) and the WordPress
plugin's signed GET/POST /webhooks/woocommerce/<license_id>/replies
(routes/webhook_routes.py). The rules themselves are tested in
tests/test_reply_texts.py.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest routes/tests/test_replies_routes.py
"""

import base64
import json
import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask, g

import reply_texts
import site_key


class _Tenant:
    def __init__(self):
        self.shopify_domain = "tiles.myshopify.com"
        self.license_id = "L1"
        self.tenant_id = "t1"
        self.status = "active"
        self.features = {"handoff": {"enabled": False}}


@pytest.fixture()
def tenant():
    return _Tenant()


# ── Shopify ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def shopify(tenant, monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    monkeypatch.setattr(sa, "_replies_tenant", lambda shop: (tenant, None))
    commits = []
    monkeypatch.setattr(sa, "_commit_tenant", lambda: commits.append(True))
    app = Flask(__name__)
    app.register_blueprint(sa.shopify_admin_bp)
    client = app.test_client()
    client.commits = commits
    return client


def test_shopify_get_lists_every_message(shopify):
    r = shopify.get("/shopify/admin/replies")
    body = r.get_json()
    assert r.status_code == 200
    assert len(body["messages"]) == len(reply_texts.all_messages())
    assert body["groups"][0] == "Greeting & general" and body["max_length"] == reply_texts.MAX_LENGTH
    row = next(m for m in body["messages"] if m["key"] == "cart.added")
    assert row["edited"] is False and row["text"] == row["default"]
    assert row["placeholders"] == ["product", "quantity"] and row["where"] == "website"


def test_shopify_save_then_reset(shopify, tenant):
    r = shopify.post("/shopify/admin/replies", json={"replies": {"cart.show": "Your cart:"}})
    assert r.status_code == 200 and shopify.commits == [True]
    assert tenant.features == {"handoff": {"enabled": False}, "replies": {"cart.show": "Your cart:"}}
    row = next(m for m in r.get_json()["messages"] if m["key"] == "cart.show")
    assert row["edited"] is True and row["text"] == "Your cart:"

    r = shopify.post("/shopify/admin/replies", json={"replies": {"cart.show": ""}})
    assert r.status_code == 200
    assert tenant.features == {"handoff": {"enabled": False}}


def test_shopify_save_refuses_a_bad_text_and_saves_nothing(shopify, tenant):
    r = shopify.post("/shopify/admin/replies",
                     json={"replies": {"cart.show": "Your cart:", "cart.added": "Added."}})
    body = r.get_json()
    assert r.status_code == 400 and shopify.commits == []
    assert "cart.added" in body["errors"] and "Missing {product}" in body["errors"]["cart.added"]
    assert tenant.features == {"handoff": {"enabled": False}}


def test_shopify_save_malformed(shopify):
    assert shopify.post("/shopify/admin/replies", json={"cart.show": "x"}).status_code == 400


# ── WordPress plugin (signed) ────────────────────────────────────────────────

@pytest.fixture()
def plugin(tenant, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    import routes.webhook_routes as wr

    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    tenant.features = {"site_key": {"public_key": base64.b64encode(pub).decode()}}
    commits = []
    monkeypatch.setattr(wr.db.session, "commit", lambda: commits.append(True))

    app = Flask(__name__)
    app.register_blueprint(wr.webhook_bp)

    @app.before_request
    def _tenant():
        g.tenant = tenant

    c = app.test_client()

    def call(method, purpose, body=b""):
        headers = {"X-MiraQ-License-Id": "L1", "Content-Type": "application/json"}
        headers.update(site_key.sign_request(key, purpose, body))
        return c.open("/webhooks/woocommerce/L1/replies", method=method, data=body, headers=headers)

    call.commits = commits
    return call


def test_plugin_get(plugin):
    r = plugin("GET", "replies-list")
    assert r.status_code == 200 and len(r.get_json()["messages"]) == len(reply_texts.all_messages())


def test_plugin_save_with_windows_line_breaks(plugin, tenant):
    default = reply_texts.get_message("bulk.start").default
    body = json.dumps({"replies": {
        "flow.no_thanks": "Sure!\r\nAnything else?",
        "bulk.start": default.replace("\r\n", "\n").replace("\n", "\r\n"),   # unchanged text
    }}).encode()
    r = plugin("POST", "replies-save", body)
    assert r.status_code == 200 and plugin.commits == [True]
    assert tenant.features["replies"] == {"flow.no_thanks": "Sure!\nAnything else?"}


def test_plugin_save_refuses_a_bad_text(plugin, tenant):
    body = json.dumps({"replies": {"order.placed": "Order placed."}}).encode()
    r = plugin("POST", "replies-save", body)
    assert r.status_code == 400 and plugin.commits == []
    assert "order.placed" in r.get_json()["errors"] and "replies" not in tenant.features


def test_plugin_needs_the_right_signature(plugin):
    # Signed for another purpose: refused.
    r = plugin("POST", "replies-list", json.dumps({"replies": {}}).encode())
    assert r.status_code == 401
