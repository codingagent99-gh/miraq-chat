"""
Tests for the WhatsApp store admin routes: the link pages and export file
(routes/channel_admin.py), Shopify's staff login through the app's own OAuth
callback (routes/shopify_oauth.py), the WordPress plugin's signed calls
(routes/webhook_routes.py) and the Shopify app's admin list
(routes/shopify_admin.py). The chat side is in tests/test_channel_admin.py.

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest routes/tests/test_channel_admin_routes.py
"""

import io
import os
import uuid
from types import SimpleNamespace

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")
os.environ.setdefault("TENANT_ENC_KEY", "a1Fd4gNfRBGNIG6RwM2D3yEpi7uzsuHM0ZFCcGIFx1w=")

import pytest
from flask import Flask

import channel_admin as ca
from models import db
from models.channel_admin import ChannelAdmin, ChannelAdminRequest

NUMBER = "919876543210"
BASE = "https://m.example/api"


def _tenant(backend="shopify"):
    return SimpleNamespace(tenant_id=uuid.uuid4(), db_name=None, features={}, is_active=True,
                           ecommerce_backend=backend, shopify_domain="tiles.myshopify.com",
                           wp_base_url="https://tiles.example", site_domain="tiles.example",
                           status="active", license_id="L1")


@pytest.fixture()
def tenant():
    return _tenant()


@pytest.fixture()
def app(monkeypatch, tenant):
    import channel_link
    import models
    import routes.channel_admin as rca
    monkeypatch.setattr(channel_link, "public_base_url", lambda: BASE)
    monkeypatch.setattr(rca, "public_base_url", lambda: BASE)
    monkeypatch.setattr(ca, "offered", lambda t: True)   # a custom-app store
    monkeypatch.setattr(ca, "sign_in_available", lambda t: True)
    monkeypatch.setattr(rca, "bind_tenant_db", lambda t: None)
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite://", SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    app.register_blueprint(rca.channel_admin_bp)
    with app.app_context():
        monkeypatch.setattr(models.Tenant, "query",
                            SimpleNamespace(get=lambda key: tenant if key == tenant.tenant_id else None))
        from models.channel_connection import ChannelConnection
        db.metadata.create_all(bind=db.engine, tables=[ChannelAdmin.__table__, ChannelAdminRequest.__table__,
                                                       ChannelConnection.__table__])
        yield app
        db.session.remove()


def _state(app, tenant):
    with app.test_request_context("/"):
        return ca.create_request(tenant, "whatsapp", NUMBER).split("s=", 1)[1]


# ── start page ──

def test_start_page_shopify_goes_to_staff_login(app, tenant, monkeypatch):
    import shopify_apps
    monkeypatch.setattr(shopify_apps, "app_for_shop",
                        lambda shop: SimpleNamespace(client_id="cid", client_secret="sec", custom=True))
    state = _state(app, tenant)
    r = app.test_client().get(f"{ca.START_PATH}?s={state}")
    page = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "+9198\u2022\u2022\u2022\u2022\u2022210" in page and "tiles" in page and "Shopify admin" in page
    assert "https://tiles.myshopify.com/admin/oauth/authorize?" in page
    assert "grant_options%5B%5D=per-user" in page and f"state={state}" in page
    assert NUMBER not in page


def test_start_page_woocommerce_goes_to_wp_admin(app, tenant):
    tenant.ecommerce_backend = "woocommerce"
    state = _state(app, tenant)
    page = app.test_client().get(f"{ca.START_PATH}?s={state}").get_data(as_text=True)
    assert f"https://tiles.example/wp-admin/admin.php?page=miraq-whatsapp-admin&amp;s={state}" in page


def test_start_page_refuses_bad_or_used_links(app, tenant):
    client = app.test_client()
    assert client.get(f"{ca.START_PATH}?s=nonsense").status_code == 404
    state = _state(app, tenant)
    with app.test_request_context("/"):
        ca.consume_request(state)
    assert client.get(f"{ca.START_PATH}?s={state}").status_code == 410


# ── Shopify staff login → Link ──

@pytest.fixture()
def oauth(app, monkeypatch):
    import routes.shopify_oauth as so
    shopify_app = SimpleNamespace(client_id="cid", client_secret="sec", custom=True)
    monkeypatch.setattr(so, "_app_or_error", lambda cid, shop, where: (shopify_app, None))
    monkeypatch.setattr(so, "_verify_oauth_hmac", lambda args, secret: args.get("hmac") == "good")
    app.register_blueprint(so.shopify_oauth_bp)
    answers = {}

    class _Resp:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    import routes.channel_admin as rca
    monkeypatch.setattr(rca.http_requests, "post",
                        lambda url, data, timeout: _Resp(answers.get("payload", {})))
    return answers


def _callback(app, state, hmac="good", shop="tiles.myshopify.com"):
    return app.test_client().get("/shopify/auth/callback/cid",
                                 query_string={"shop": shop, "code": "c0de", "state": state, "hmac": hmac})


def test_staff_login_then_link(app, tenant, oauth):
    oauth["payload"] = {"access_token": "x", "associated_user": {"id": 7, "first_name": "Asha", "last_name": "Rao"}}
    state = _state(app, tenant)
    r = _callback(app, state)
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Link WhatsApp +9198" in page
    assert f"action='{BASE}{ca.CONFIRM_PATH}'" in page
    code = page.split("name='c' value='", 1)[1].split("'", 1)[0]

    client = app.test_client()
    assert client.post(ca.CONFIRM_PATH, data={"s": state, "c": "wrong"}).status_code == 410
    r = client.post(ca.CONFIRM_PATH, data={"s": state, "c": code})
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "WhatsApp linked" in page
    # No WhatsApp connection saved: nothing sent, the old wording, no back button.
    assert "send <strong>admin</strong>" in page and "Back to WhatsApp chat" not in page
    with app.test_request_context("/"):
        admin = ca.find_admin("whatsapp", NUMBER)
        assert admin is not None and admin.admin_name == "Asha Rao"
    assert client.post(ca.CONFIRM_PATH, data={"s": state, "c": code}).status_code == 410


@pytest.fixture()
def whatsapp(app, tenant, monkeypatch):
    """The store's WhatsApp connection, and the webhook service's
    /internal/send-message (answer in whatsapp["status"]; posts in whatsapp["posts"])."""
    import requests
    from models.channel_connection import ChannelConnection
    monkeypatch.setenv("WHATSAPP_WEBHOOK_URL", "https://wh.example/")
    db.session.add(ChannelConnection(tenant_id=tenant.tenant_id, channel="whatsapp",
                                     external_account_id="1066", status="active",
                                     phone_display="+91 98000 00001"))
    db.session.commit()
    sent = {"status": 200, "posts": []}
    other_post = requests.post          # the staff login's token exchange, when faked

    def post(url, **kw):
        if not url.startswith("https://wh.example/"):
            return other_post(url, **kw)
        sent["posts"].append((url, kw["json"]))
        return SimpleNamespace(status_code=sent["status"], json=lambda: {"sent": sent["status"] == 200})

    monkeypatch.setattr(requests, "post", post)
    return sent


def test_staff_login_link_sends_the_admin_menu(app, tenant, oauth, whatsapp):
    oauth["payload"] = {"access_token": "x", "associated_user": {"id": 7, "first_name": "Asha"}}
    state = _state(app, tenant)
    code = _callback(app, state).get_data(as_text=True).split("name='c' value='", 1)[1].split("'", 1)[0]
    page = app.test_client().post(ca.CONFIRM_PATH, data={"s": state, "c": code}).get_data(as_text=True)
    assert "We've sent you a message on WhatsApp" in page
    assert "href='https://wa.me/919800000001'>Back to WhatsApp chat" in page and "window.close()" in page
    [(url, body)] = whatsapp["posts"]
    assert url == "https://wh.example/internal/send-message"
    assert body["channel_account_id"] == "1066" and body["recipient_id"] == NUMBER
    [menu] = body["messages"]
    assert menu["interactive"]["body"]["text"].startswith("You're signed in as a store admin.")
    assert [b["reply"]["title"] for b in menu["interactive"]["action"]["buttons"]] == \
        ["Export reply text", "Admin sign out"]


def test_link_page_when_the_message_isnt_sent(app, tenant, oauth, whatsapp):
    whatsapp["status"] = 500
    oauth["payload"] = {"access_token": "x", "associated_user": {"id": 7}}
    state = _state(app, tenant)
    code = _callback(app, state).get_data(as_text=True).split("name='c' value='", 1)[1].split("'", 1)[0]
    page = app.test_client().post(ca.CONFIRM_PATH, data={"s": state, "c": code}).get_data(as_text=True)
    assert "WhatsApp linked" in page and "send <strong>admin</strong>" in page
    assert "We've sent you" not in page and "https://wa.me/919800000001" in page
    with app.test_request_context("/"):
        assert ca.find_admin("whatsapp", NUMBER) is not None


def test_callback_without_a_staff_user_links_nothing(app, tenant, oauth):
    oauth["payload"] = {"access_token": "x", "scope": "read_products"}      # an offline answer
    state = _state(app, tenant)
    assert _callback(app, state).status_code == 403
    with app.test_request_context("/"):
        assert ca.consume_request(state, confirm_code="x") is None


def test_callback_checks_signature_and_store(app, tenant, oauth):
    oauth["payload"] = {"associated_user": {"id": 7}}
    state = _state(app, tenant)
    assert _callback(app, state, hmac="bad").status_code == 401
    assert _callback(app, state, shop="other.myshopify.com").status_code == 404


def test_install_states_still_go_to_the_install(app, oauth, monkeypatch):
    import routes.shopify_oauth as so
    monkeypatch.setattr(so, "_valid_state", lambda state, shop, secret: False)
    r = _callback(app, "nonce.123.sig")
    assert r.status_code == 302 and "/shopify/install" in r.headers["Location"]


# ── export file ──

def test_export_file(app, tenant):
    tenant.features = {"replies": {"cart.show": "Your basket:"}}
    with app.test_request_context("/"):
        url = ca.file_url(tenant)
    path = url[len(BASE):]
    r = app.test_client().get(path)
    assert r.status_code == 200 and r.mimetype.endswith("spreadsheetml.sheet")
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(r.data)).active
    assert [c.value for c in ws[1]] == ["Message name", "Default message", "Your message",
                                        "Edited by", "Edited on"]
    assert any(row[2].value == "Your basket:" for row in ws.iter_rows(min_row=2))
    assert app.test_client().get(path.replace("miraq-reply-text.xlsx", "other.xlsx")).status_code == 404
    assert app.test_client().get(f"{ca.FILE_PATH}/miraq-reply-text.xlsx?k=bad").status_code == 404


# ── WordPress plugin calls ──

@pytest.fixture()
def plugin(app, tenant, monkeypatch):
    import routes.webhook_routes as wr
    tenant.ecommerce_backend = "woocommerce"
    purposes = []

    def store_call(license_id, purpose, label):
        purposes.append(purpose)
        return tenant, None

    monkeypatch.setattr(wr, "_store_call", store_call)
    import store_registry
    monkeypatch.setattr(store_registry, "bind_tenant_db", lambda t: None)
    app.register_blueprint(wr.webhook_bp)
    client = app.test_client()
    client.purposes = purposes
    return client


def test_plugin_link_flow(app, tenant, plugin):
    state = _state(app, tenant)
    r = plugin.get(f"/webhooks/woocommerce/L1/channel-admin-request?s={state}")
    assert r.status_code == 200 and r.get_json() == {"number": "+9198\u2022\u2022\u2022\u2022\u2022210",
                                                     "store": "tiles.example"}
    r = plugin.post("/webhooks/woocommerce/L1/channel-admin-link", json={"state": state, "name": "Asha"})
    assert r.status_code == 200 and r.get_json()["notified"] is False and r.get_json()["chat_url"] == ""
    assert plugin.post("/webhooks/woocommerce/L1/channel-admin-link",
                       json={"state": state, "name": "Asha"}).status_code == 410
    assert plugin.get(f"/webhooks/woocommerce/L1/channel-admin-request?s={state}").status_code == 410
    [entry] = plugin.get("/webhooks/woocommerce/L1/channel-admins").get_json()["admins"]
    assert entry["name"] == "Asha"
    r = plugin.post("/webhooks/woocommerce/L1/channel-admins-remove", json={"id": entry["id"]})
    assert r.status_code == 200 and r.get_json()["admins"] == []
    assert plugin.purposes == ["channel-admin-request", "channel-admin-link", "channel-admin-link",
                               "channel-admin-request", "channel-admins-list", "channel-admins-remove"]


def test_plugin_link_sends_the_admin_menu(app, tenant, plugin, whatsapp):
    state = _state(app, tenant)
    r = plugin.post("/webhooks/woocommerce/L1/channel-admin-link", json={"state": state, "name": "Asha"})
    assert r.status_code == 200
    assert r.get_json() == {"number": "+9198\u2022\u2022\u2022\u2022\u2022210", "notified": True,
                            "chat_url": "https://wa.me/919800000001"}
    assert whatsapp["posts"][0][1]["recipient_id"] == NUMBER


def test_plugin_refuses_another_stores_state(app, tenant, plugin):
    other = _tenant("woocommerce")
    state = f"cadm.{other.tenant_id.hex}.abc"
    assert plugin.get(f"/webhooks/woocommerce/L1/channel-admin-request?s={state}").status_code == 410
    assert plugin.post("/webhooks/woocommerce/L1/channel-admin-link", json={"state": state}).status_code == 410
    assert plugin.post("/webhooks/woocommerce/L1/channel-admin-link", json={}).status_code == 400


# ── Shopify app's admin list ──

def test_shopify_admin_list_and_remove(app, tenant, monkeypatch):
    import routes.shopify_admin as sa
    monkeypatch.setattr(sa, "_session", lambda: ("tiles.myshopify.com", object(), "token"))
    monkeypatch.setattr(sa, "_bind_store_db", lambda shop: (tenant, None))
    app.register_blueprint(sa.shopify_admin_bp)
    with app.test_request_context("/"):
        row = ca.link_admin("whatsapp", NUMBER, "Asha")
        row_id = str(row.id)
    client = app.test_client()
    [entry] = client.get("/shopify/admin/channel-admins").get_json()["admins"]
    assert entry["id"] == row_id and entry["number"].endswith("210")
    assert client.post("/shopify/admin/channel-admins/remove", json={"id": str(uuid.uuid4())}).status_code == 404
    r = client.post("/shopify/admin/channel-admins/remove", json={"id": row_id})
    assert r.status_code == 200 and r.get_json() == {"admins": []}


# ── /chat/channel end to end (connection and store lookup faked) ──

@pytest.fixture()
def channel(app, tenant, monkeypatch):
    import routes.channel as rc
    from models import Tenant
    monkeypatch.setattr(rc, "_authorized", lambda: True)
    connection = SimpleNamespace(is_active=True, tenant_id=tenant.tenant_id, get_settings=lambda: {})
    monkeypatch.setattr(rc, "ChannelConnection",
                        SimpleNamespace(query=SimpleNamespace(filter_by=lambda **kw: SimpleNamespace(first=lambda: connection))))
    from models import Conversation
    original_get = db.session.get

    def get(model, key, **kw):
        if model is Tenant:
            return tenant
        if model is Conversation:
            return None
        return original_get(model, key, **kw)

    monkeypatch.setattr(db.session, "get", get)
    monkeypatch.setattr(rc.channel_link, "find_link", lambda channel, user_id: None)
    monkeypatch.setattr(rc, "bind_tenant_db", lambda t: None)
    monkeypatch.setattr(rc.channel_link, "ensure_tables", lambda t: None)
    dispatched = []
    monkeypatch.setattr(rc, "_dispatch_chat", lambda *a, **k: dispatched.append(a) or (200, {"bot_message": "chat"}))
    app.register_blueprint(rc.channel_bp)
    client = app.test_client()
    client.dispatched = dispatched
    return client


def _turn(client, message="", reply_id="", attachment=None):
    body = {"channel": "whatsapp", "channel_account_id": "PN1", "user_id": NUMBER, "message": message}
    if reply_id:
        body["reply_id"] = reply_id
    if attachment is not None:
        body["attachment"] = attachment
    return client.post("/chat/channel", json=body)


def test_channel_route_admin_flow(app, tenant, channel):
    import base64
    import reply_csv
    r = _turn(channel, "admin")
    assert r.status_code == 200 and r.get_json()["intent"] == "channel_admin"
    assert r.get_json()["messages"][0]["interactive"]["type"] == "cta_url"
    assert channel.dispatched == []

    with app.test_request_context("/"):
        ca.link_admin("whatsapp", NUMBER, "Asha")
    r = _turn(channel, reply_id="s:export reply text")              # the menu button
    assert r.get_json()["messages"][0]["type"] == "document"

    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(reply_csv.build_xlsx({})))
    for row in wb.active.iter_rows(min_row=2):
        if row[0].value == "Showing the cart":
            row[2].value = "Your basket:"
    out = io.BytesIO()
    wb.save(out)
    att = {"type": "document", "filename": "miraq-reply-text.xlsx",
           "mime_type": reply_csv.XLSX_MIME, "content_b64": base64.b64encode(out.getvalue()).decode()}
    r = _turn(channel, attachment=att)
    assert r.get_json()["messages"][0]["interactive"]["body"]["text"].startswith("1 message will change.")
    r = _turn(channel, reply_id="s:save")
    assert r.get_json()["messages"][0]["text"]["body"] == "Saved. 1 message updated."
    assert tenant.features["replies"] == {"cart.show": "Your basket:"}

    # Normal chat, admin or not. (What happens after the dispatch needs tables
    # these tests don't have; only reaching the chat matters here.)
    _turn(channel, "show me grey tiles")
    assert len(channel.dispatched) == 1 and channel.dispatched[0][0]["message"] == "show me grey tiles"


def test_channel_route_file_from_a_shopper(app, channel):
    import base64
    att = {"type": "document", "filename": "f.csv", "content_b64": base64.b64encode(b"a,b").decode()}
    r = _turn(channel, attachment=att)
    assert r.status_code == 200 and "only read text messages" in r.get_data(as_text=True)
    assert _turn(channel, attachment={"type": "document", "content_b64": "%%%"}).status_code == 400
    assert channel.dispatched == []
