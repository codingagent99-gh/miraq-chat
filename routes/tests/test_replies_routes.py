"""
Tests for the Bot replies admin routes: the Shopify app's
GET/POST /shopify/admin/replies (routes/shopify_admin.py) and the WordPress
plugin's signed GET/POST /webhooks/woocommerce/<license_id>/replies
(routes/webhook_routes.py), and both sides' CSV download and check
(reply_csv.py, tested in tests/test_reply_csv.py). The rules themselves are tested in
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
    assert tenant.features["replies"] == {"cart.show": "Your cart:"}
    row = next(m for m in r.get_json()["messages"] if m["key"] == "cart.show")
    assert row["edited"] is True and row["text"] == "Your cart:"

    r = shopify.post("/shopify/admin/replies", json={"replies": {"cart.show": ""}})
    assert r.status_code == 200
    assert "replies" not in tenant.features and tenant.features["handoff"] == {"enabled": False}


def test_shopify_save_refuses_a_bad_text_and_saves_nothing(shopify, tenant):
    r = shopify.post("/shopify/admin/replies",
                     json={"replies": {"cart.show": "Your cart:", "order.placed": "Placed."}})
    body = r.get_json()
    assert r.status_code == 400 and shopify.commits == []
    assert "Keep {order_number}" in body["errors"]["order.placed"]
    assert tenant.features == {"handoff": {"enabled": False}}


def test_shopify_save_shows_a_notice_first_then_saves(shopify, tenant):
    edits = {"greeting.welcome": "Hi!", "cart.show": "Your cart:"}
    r = shopify.post("/shopify/admin/replies", json={"replies": edits, "confirmed": []})
    assert r.status_code == 409 and shopify.commits == [] and "replies" not in tenant.features
    assert r.get_json()["notices"] == {
        "greeting.welcome": "We recommend keeping {store_name}. It's filled in with your store's name."}
    r = shopify.post("/shopify/admin/replies", json={"replies": edits, "confirmed": ["greeting.welcome"]})
    assert r.status_code == 200 and tenant.features["replies"] == edits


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

    def call(method, purpose, body=b"", path="replies"):
        headers = {"X-MiraQ-License-Id": "L1", "Content-Type": "application/json"}
        headers.update(site_key.sign_request(key, purpose, body))
        return c.open("/webhooks/woocommerce/L1/" + path, method=method, data=body, headers=headers)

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


def test_plugin_save_shows_a_notice_first_then_saves(plugin, tenant):
    edits = {"greeting.welcome": "Hi!"}
    r = plugin("POST", "replies-save", json.dumps({"replies": edits, "confirmed": []}).encode())
    assert r.status_code == 409 and list(r.get_json()["notices"]) == ["greeting.welcome"]
    assert "replies" not in tenant.features
    body = json.dumps({"replies": edits, "confirmed": ["greeting.welcome"]}).encode()
    assert plugin("POST", "replies-save", body).status_code == 200 and tenant.features["replies"] == edits


def test_older_plugin_without_notices_can_still_save(plugin, tenant):
    r = plugin("POST", "replies-save", json.dumps({"replies": {"greeting.welcome": "Hi!"}}).encode())
    assert r.status_code == 200 and tenant.features["replies"] == {"greeting.welcome": "Hi!"}


def test_plugin_needs_the_right_signature(plugin):
    # Signed for another purpose: refused.
    r = plugin("POST", "replies-list", json.dumps({"replies": {}}).encode())
    assert r.status_code == 401


# ── CSV ──────────────────────────────────────────────────────────────────────

def _csv_with(content: str, label: str, text: str) -> bytes:
    import csv
    import io
    rows = list(csv.reader(io.StringIO(content.lstrip("\ufeff"), newline="")))
    for r in rows:
        if r[0] == label:
            r[2] = text
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def test_shopify_csv_download_and_check_saves_nothing(shopify, tenant):
    r = shopify.get("/shopify/admin/replies/csv")
    body = r.get_json()
    assert r.status_code == 200 and body["filename"] == "miraq-reply-text.csv"
    data = _csv_with(body["content"], reply_texts.get_message("cart.show").label, "Your basket:")
    r = shopify.post("/shopify/admin/replies/csv-check",
                     json={"content_b64": base64.b64encode(data).decode()})
    assert r.status_code == 200 and r.get_json()["texts"] == {"cart.show": "Your basket:"}
    assert shopify.commits == [] and tenant.features == {"handoff": {"enabled": False}}


def test_shopify_csv_check_refuses_a_wrong_file(shopify):
    data = base64.b64encode(b"a,b\n1,2\n").decode()
    r = shopify.post("/shopify/admin/replies/csv-check", json={"content_b64": data})
    assert r.status_code == 400 and "reply text file" in r.get_json()["error"]
    assert shopify.post("/shopify/admin/replies/csv-check", json={"content_b64": "%%%"}).status_code == 400
    assert shopify.post("/shopify/admin/replies/csv-check", json={}).status_code == 400


def test_plugin_csv_download_and_check(plugin, tenant):
    r = plugin("GET", "replies-csv", path="replies-csv")
    assert r.status_code == 200
    data = _csv_with(r.get_json()["content"], reply_texts.get_message("order.placed").label, "Placed.")
    body = json.dumps({"content_b64": base64.b64encode(data).decode()}).encode()
    r = plugin("POST", "replies-csv-check", body, path="replies-csv-check")
    result = r.get_json()
    assert r.status_code == 200 and "order.placed" in result["errors"] and len(result["problems"]) == 1
    assert plugin.commits == [] and "replies" not in tenant.features


def test_plugin_csv_needs_its_own_signature(plugin):
    assert plugin("GET", "replies-list", path="replies-csv").status_code == 401
    body = json.dumps({"content_b64": ""}).encode()
    assert plugin("POST", "replies-save", body, path="replies-csv-check").status_code == 401


def test_shopify_csv_check_reads_an_excel_file(shopify):
    import io
    import reply_csv
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(reply_csv.build_xlsx({})))
    for row in wb.active.iter_rows(min_row=2):
        if row[0].value == reply_texts.get_message("cart.show").label:
            row[2].value = "Your basket:"
    out = io.BytesIO()
    wb.save(out)
    r = shopify.post("/shopify/admin/replies/csv-check",
                     json={"content_b64": base64.b64encode(out.getvalue()).decode()})
    assert r.status_code == 200 and r.get_json()["texts"] == {"cart.show": "Your basket:"}


# ── who edited ──

def test_shopify_save_records_the_staff_member(shopify, tenant, monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "staff_name", lambda shop, app, token: "Diya K")
    tenant.features["store_timezone"] = "Asia/Kolkata"
    r = shopify.post("/shopify/admin/replies", json={"replies": {"cart.show": "Your cart:"}})
    meta = tenant.features["replies_meta"]["cart.show"]
    assert (meta["by"], meta["via"]) == ("Diya K", "shopify")
    body = r.get_json()
    assert body["last_edit"]["by"] == "Diya K" and body["last_edit"]["on"].endswith("IST")
    row = next(m for m in body["messages"] if m["key"] == "cart.show")
    assert row["last_edit"] == body["last_edit"]


def test_plugin_save_records_the_user_and_site_time_zone(plugin, tenant):
    body = json.dumps({"replies": {"cart.show": "Your cart:"}, "editor": "Ravi S",
                       "timezone": "Asia/Kolkata"}).encode()
    r = plugin("POST", "replies-save", body)
    assert r.status_code == 200
    assert tenant.features["store_timezone"] == "Asia/Kolkata"
    meta = tenant.features["replies_meta"]["cart.show"]
    assert (meta["by"], meta["via"]) == ("Ravi S", "wordpress")
    assert r.get_json()["last_edit"]["on"].endswith("IST")


def test_plugin_get_learns_the_site_time_zone(plugin, tenant):
    assert plugin("GET", "replies-list", path="replies?tz=%2B05%3A30").status_code == 200
    assert tenant.features["store_timezone"] == "+05:30" and plugin.commits == [True]
    assert plugin("GET", "replies-list", path="replies?tz=Not%2FAZone").status_code == 200
    assert tenant.features["store_timezone"] == "+05:30" and plugin.commits == [True]
