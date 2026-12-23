"""
Tests for messages MiraQ sends to a WhatsApp chat on its own (whatsapp_push.py)
and the shopper's "You're signed in" message and page on WhatsApp
(routes/channel_link.py). The admin link's message is tested in
test_channel_admin_routes.py.

    ECOMMERCE_BACKEND=shopify python -m pytest -q --noconftest routes/tests/test_whatsapp_push.py
"""

import os
import uuid
from types import SimpleNamespace

os.environ.setdefault("ECOMMERCE_BACKEND", "shopify")
os.environ.setdefault("TENANT_ENC_KEY", "a1Fd4gNfRBGNIG6RwM2D3yEpi7uzsuHM0ZFCcGIFx1w=")

import pytest
import requests
from flask import Flask

import whatsapp_push
from models import db
from models.channel_connection import ChannelConnection

NUMBER = "919876543210"


@pytest.fixture()
def tenant():
    return SimpleNamespace(tenant_id=uuid.uuid4(), ecommerce_backend="shopify")


@pytest.fixture()
def app():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite://", SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        db.metadata.create_all(bind=db.engine, tables=[ChannelConnection.__table__])
        yield app
        db.session.remove()


@pytest.fixture()
def webhook(monkeypatch):
    monkeypatch.setenv("WHATSAPP_WEBHOOK_URL", "https://wh.example")
    sent = {"status": 200, "posts": []}

    def post(url, json, headers, timeout):
        sent["posts"].append((url, json, headers))
        if sent["status"] == "down":
            raise requests.ConnectionError("refused")
        return SimpleNamespace(status_code=sent["status"], json=lambda: {"sent": sent["status"] == 200})

    monkeypatch.setattr(requests, "post", post)
    return sent


def _connect(tenant, phone="+91 98000 00001", **kw):
    db.session.add(ChannelConnection(tenant_id=tenant.tenant_id, channel="whatsapp",
                                     external_account_id="1066", status="active",
                                     phone_display=phone, **kw))
    db.session.commit()


# ── whatsapp_push ──

@pytest.mark.parametrize("phone,url", [
    ("+91 98000 00001", "https://wa.me/919800000001"),
    ("+1 (555) 010-2030", "https://wa.me/15550102030"),
    (None, ""),
    ("12", ""),
])
def test_chat_url(phone, url):
    assert whatsapp_push.chat_url(SimpleNamespace(phone_display=phone)) == url
    assert whatsapp_push.chat_url(None) == ""


def test_send(app, tenant, webhook):
    _connect(tenant)
    assert whatsapp_push.send(tenant, NUMBER, [{"type": "text"}]) is True
    [(url, body, headers)] = webhook["posts"]
    assert url == "https://wh.example/internal/send-message"
    assert body == {"channel_account_id": "1066", "recipient_id": NUMBER, "messages": [{"type": "text"}]}
    assert "X-MiraQ-Channel-Key" in headers


def test_send_reports_failures(app, tenant, webhook, monkeypatch):
    assert whatsapp_push.send(tenant, NUMBER, []) is False          # no connection
    assert webhook["posts"] == []
    _connect(tenant)
    webhook["status"] = 500
    assert whatsapp_push.send(tenant, NUMBER, []) is False
    webhook["status"] = "down"
    assert whatsapp_push.send(tenant, NUMBER, []) is False
    monkeypatch.delenv("WHATSAPP_WEBHOOK_URL")
    webhook["status"] = 200
    assert whatsapp_push.send(tenant, NUMBER, []) is False
    assert len(webhook["posts"]) == 2


def test_no_message_for_a_connection_with_a_bad_token(app, tenant, webhook):
    _connect(tenant, token_status="invalid")
    assert whatsapp_push.send(tenant, NUMBER, []) is False and webhook["posts"] == []


# ── shopper sign-in ──

def _link():
    return SimpleNamespace(email_display="a\u2022\u2022\u2022@tiles.example", notice_pending=True)


def _row():
    return SimpleNamespace(channel="whatsapp", channel_user_id=NUMBER)


def test_signed_in_message(app, tenant, webhook):
    from routes.channel_link import notify_signed_in
    _connect(tenant)
    link = _link()
    assert notify_signed_in(tenant, _row(), link) is True
    assert link.notice_pending is False
    [message] = webhook["posts"][0][1]["messages"]
    assert message["to"] == NUMBER
    assert message["interactive"]["body"]["text"] == (
        "\u2705 You're signed in as a\u2022\u2022\u2022@tiles.example. Not you? Reply Sign out.")
    rows = message["interactive"]["action"]["sections"][0]["rows"]
    assert [r["title"] for r in rows] == ["Show me my recent orders", "Reorder my last order", "Track my order"]


def test_signed_in_message_not_sent_keeps_the_notice(app, tenant, webhook):
    from routes.channel_link import notify_signed_in
    _connect(tenant)
    webhook["status"] = 500
    link = _link()
    assert notify_signed_in(tenant, _row(), link) is False
    assert link.notice_pending is True          # shown on their next message instead


def _page(app, tenant, sent):
    from routes.channel_link import _signed_in_page
    with app.test_request_context("/"):
        body, status, _headers = _signed_in_page(tenant, _row(), _link(), sent)
        assert status == 200
        return body


def test_signed_in_page_after_the_message(app, tenant):
    _connect(tenant)
    page = _page(app, tenant, True)
    assert "We've sent you a message on WhatsApp. You can close this page" in page
    assert "href='https://wa.me/919800000001'>Back to WhatsApp chat" in page
    assert "window.close()" in page and "reply \u201cSign out\u201d" in page


def test_signed_in_page_without_the_message(app, tenant):
    _connect(tenant, phone=None)
    page = _page(app, tenant, False)
    assert "Go back to WhatsApp and send your question again" in page
    assert "We've sent you" not in page and "Back to WhatsApp chat" not in page
