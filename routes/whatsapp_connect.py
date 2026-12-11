"""
routes/whatsapp_connect.py — the merchant connects their WhatsApp Business
number to their store themselves, through Meta's Embedded Signup.

WHAT IT CONNECTS
  An existing WhatsApp Business app number ("coexistence",
  featureType whatsapp_business_app_onboarding): the merchant keeps using the
  WhatsApp Business app on their phone, and MiraQ answers customers through
  the Cloud API with the same number. The number is already registered, so it
  is never registered or deregistered here.

FLOW
  GET  /whatsapp/connect?shop=|license=&t=
        Opened in a pop-up from the store's admin (the custom Shopify app's
        WhatsApp page, or the plugin's WhatsApp tab). `t` is the owner token
        (merchant_session.py), the same proof the Instagram connect uses.
        The page loads Meta's JavaScript SDK and, on the merchant's click,
        launches Embedded Signup with META_WHATSAPP_CONFIG_ID. It is hosted
        here, on MiraQ's own domain, so only that one domain has to be listed
        in the Meta app (Facebook Login for Business → Allowed domains), not
        every store's admin.
  POST /whatsapp/complete   {shop|license, t, code, waba_id?, phone_number_id?}
        Posted by that page as soon as Embedded Signup finishes (the code is
        valid for 30 seconds). Server to server:
          1. exchange the code for the business token (GET /oauth/access_token);
          2. find the number: the WABA from the page's session info, or from
             debug_token when the page had none; then GET /<WABA>/phone_numbers
             with the business token — which also proves the token covers that
             WABA, so an edited waba_id gets nothing;
          3. same rule as Instagram: a number connected to another store is
             refused; one WhatsApp number per store;
          4. subscribe MiraQ's app to the WABA's webhooks
             (POST /<WABA>/subscribed_apps, business token);
          5. coexistence: sync the app's contacts and message history once
             (POST /<PHONE_NUMBER_ID>/smb_app_data); Meta requires it within
             24 hours of onboarding;
          6. save the channel_connections row: external_account_id = phone
             number ID, business_account_id = WABA, display_name = verified
             name, phone_display, login_type "embedded_signup", the business
             token encrypted (it doesn't expire).
        Answers JSON for the page: {status, number, name, message}.

  Settings: the "Reply only to messages with text" switch (text_only, the
  same one Instagram has; off by default), via update_settings().

  Disconnect (disconnect_store(): the custom app, the plugin, uninstall, shop
  redact, DELETE /channel-connections): unsubscribe from the WABA, then delete
  the row. The number stays the merchant's.

REPLIES
  The webhook service fetches the number's business token from
  GET /channel-connections/token?channel=whatsapp&external_account_id=<phone
  number id>, so each store replies from its own number.

WHO IS OFFERED IT
  Every WordPress store and custom-distribution Shopify app; not the public
  Shopify app. tenants.features["whatsapp_connect"] = false hides it for one
  store, like instagram_connect.

CONFIG (.env)
  META_APP_ID, META_APP_SECRET   the Meta app (SilfraMessaging)
  META_WHATSAPP_CONFIG_ID        the Embedded Signup configuration (Facebook
                                 Login for Business) — required; the section
                                 is hidden without it
  META_GRAPH_VERSION             default v23.0
"""

import hashlib
import hmac
import html
import json
import os
import urllib.parse

import requests as http_requests
from flask import Blueprint, jsonify, make_response, request

import merchant_session
from chat_logger import get_logger
from models import db, ChannelConnection, Tenant
from shopify_apps import app_for_shop

logger = get_logger("miraq_chat")

whatsapp_connect_bp = Blueprint("whatsapp_connect", __name__)

META_APP_ID = os.getenv("META_APP_ID", "").strip()
META_APP_SECRET = os.getenv("META_APP_SECRET", "").strip()
META_GRAPH_VERSION = os.getenv("META_GRAPH_VERSION", "v23.0").strip()
WHATSAPP_CONFIG_ID = os.getenv("META_WHATSAPP_CONFIG_ID", "").strip()
_BASE_URL = os.getenv("SHOPIFY_APP_BASE_URL", "").rstrip("/")

_GRAPH = "https://graph.facebook.com"
_CHANNEL = "whatsapp"
_LOGIN_TYPE = "embedded_signup"
WP_PREFIX = merchant_session.WP_PREFIX
_WP_ADMIN_PAGE = "/wp-admin/admin.php?page=miraq-settings&tab=whatsapp"
_SYNC_TYPES = ("smb_app_state_sync", "history")


# ── who / where ──────────────────────────────────────────────────────────────

def is_configured() -> bool:
    return bool(META_APP_ID and META_APP_SECRET and WHATSAPP_CONFIG_ID)


def _is_wp(shop) -> bool:
    return str(shop or "").startswith(WP_PREFIX)


def wp_store(tenant) -> str:
    return f"{WP_PREFIX}{tenant.license_id}"


def _tenant_for(shop: str):
    if _is_wp(shop):
        license_id = shop[len(WP_PREFIX):]
        tenant = Tenant.query.filter_by(license_id=license_id).first() if license_id else None
    else:
        tenant = Tenant.query.filter_by(shopify_domain=shop).first()
    if tenant is None or tenant.status == "archived":
        return None
    return tenant


def _opted_out(tenant) -> bool:
    flag = (tenant.features or {}).get("whatsapp_connect") if tenant is not None else None
    return flag is False or str(flag).strip().lower() in ("false", "0", "off", "no")


def is_offered(shop: str) -> bool:
    """WordPress stores and custom Shopify apps (not the public app), unless opted out."""
    tenant = _tenant_for(shop)
    if tenant is None or _opted_out(tenant):
        return False
    if _is_wp(shop):
        return True
    try:
        return bool(app_for_shop(shop).custom)
    except Exception:
        return False


def _url(path: str) -> str:
    base = _BASE_URL or request.url_root.rstrip("/")
    return f"{base}/{path.lstrip('/')}"


def connect_url(shop: str) -> str:
    """The pop-up's address, with an owner token valid for an hour."""
    token = merchant_session.issue(shop)
    who = {"license": shop[len(WP_PREFIX):]} if _is_wp(shop) else {"shop": shop}
    return _url("whatsapp/connect?" + urllib.parse.urlencode({**who, "t": token}))


def _wp_admin_url(shop: str) -> str:
    tenant = _tenant_for(shop)
    if tenant is None:
        return ""
    base = str(tenant.wp_base_url or "").strip().rstrip("/")
    if not base and tenant.site_domain:
        base = f"https://{str(tenant.site_domain).strip().strip('/')}"
    return f"{base}{_WP_ADMIN_PAGE}" if base else ""


def current(tenant):
    """The store's connected WhatsApp number (Embedded Signup or hand-linked), or None."""
    return (ChannelConnection.query
            .filter_by(tenant_id=tenant.tenant_id, channel=_CHANNEL)
            .order_by(ChannelConnection.updated_at.desc())
            .first())


def status(tenant, shop: str, with_url: bool = True) -> dict:
    """What an admin shows. Never includes tokens."""
    if tenant is None or tenant.status == "archived" or not is_configured() or not is_offered(shop):
        return {"available": False}
    row = current(tenant)
    out = {"available": True, "connected": False, "number": None, "name": None,
           "needs_reconnect": False, "settings": None}
    if row is not None and row.is_active:
        out.update({
            "connected": True,
            "number": row.phone_display or row.display_name or row.external_account_id,
            "name": row.display_name if row.phone_display else None,
            "needs_reconnect": row.needs_reconnect,
            "settings": {k: v for k, v in row.get_settings().items() if k in EDITABLE_SETTINGS},
        })
    if with_url:
        out["connect_url"] = connect_url(shop)
    return out


# The switches the admins show for WhatsApp: only "Reply only to messages
# with text" for now (Instagram also has ai_replies).
EDITABLE_SETTINGS = ("text_only",)


def update_settings(tenant, changes: dict) -> bool:
    """Save the WhatsApp switches ({text_only}); other keys are ignored.
    False when the store has no WhatsApp number. Commits."""
    row = current(tenant) if tenant is not None else None
    if row is None:
        return False
    row.update_settings({k: v for k, v in (changes or {}).items() if k in EDITABLE_SETTINGS})
    db.session.commit()
    return True


def wp_status(tenant) -> dict:
    """The plugin's WhatsApp tab (it asks for a connect URL separately)."""
    return status(tenant, wp_store(tenant), with_url=False) if tenant is not None else {"available": False}


def wp_connect_url(tenant) -> str:
    """Only for a request the store signed with its site key."""
    return connect_url(wp_store(tenant))


# ── Graph API ────────────────────────────────────────────────────────────────

def _graph(method: str, path: str, **params):
    """Returns (ok, json). Adds appsecret_proof when a token is sent. Never logs tokens."""
    token = params.get("access_token")
    if token:
        params["appsecret_proof"] = hmac.new(META_APP_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()
    url = f"{_GRAPH}/{META_GRAPH_VERSION}/{path.lstrip('/')}"
    try:
        resp = http_requests.request(method, url, params=params, timeout=20)
        data = resp.json() if resp.content else {}
    except Exception as e:
        logger.error(f"whatsapp connect: graph {method} {path.split('?')[0]} failed | {e}")
        return False, {}
    if not isinstance(data, dict):
        data = {}
    if resp.status_code >= 400 or "error" in data:
        err = data.get("error") or {}
        logger.warning(f"whatsapp connect: graph {method} {path.split('?')[0]} -> HTTP {resp.status_code} | "
                       f"code={err.get('code')} subcode={err.get('error_subcode')} msg={err.get('message')!r}")
        return False, data
    return True, data


def _wabas_from_token(token: str) -> list:
    """The WABA IDs this business token covers (debug_token granular scopes)."""
    ok, data = _graph("GET", "debug_token", input_token=token, access_token=f"{META_APP_ID}|{META_APP_SECRET}")
    ids = []
    for scope in ((data.get("data") or {}).get("granular_scopes") or []) if ok else []:
        if scope.get("scope") in ("whatsapp_business_management", "whatsapp_business_messaging"):
            ids += [str(i) for i in scope.get("target_ids") or []]
    return list(dict.fromkeys(ids))


def unsubscribe(row) -> None:
    """Best effort: stop the WABA's webhooks coming to MiraQ. Never raises."""
    if row.channel != _CHANNEL or not row.is_embedded_signup or not row.business_account_id:
        return
    token = row.access_token
    if not token:
        return
    try:
        # Another store's row on the same WABA still needs its webhooks.
        shared = (ChannelConnection.query
                  .filter(ChannelConnection.channel == _CHANNEL,
                          ChannelConnection.business_account_id == row.business_account_id,
                          ChannelConnection.id != row.id)
                  .count())
        if shared:
            return
        ok, _ = _graph("DELETE", f"{row.business_account_id}/subscribed_apps", access_token=token)
        logger.info(f"whatsapp: WABA unsubscribed={ok} | number={row.external_account_id}")
    except Exception as e:
        logger.error(f"whatsapp: unsubscribe failed | number={row.external_account_id} | {e}")


def disconnect_store(tenant) -> int:
    """Remove the store's WhatsApp number(s), unsubscribing first. Commits."""
    rows = ChannelConnection.query.filter_by(tenant_id=tenant.tenant_id, channel=_CHANNEL).all()
    for row in rows:
        unsubscribe(row)
        db.session.delete(row)
    db.session.commit()
    return len(rows)


# ── pages ────────────────────────────────────────────────────────────────────

_STYLE = (
    "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;"
    "padding:0 1rem;line-height:1.6;color:#1a1a1a}"
    ".btn{display:inline-block;background:#1a1a1a;color:#fff;padding:.6rem 1.1rem;"
    "border-radius:8px;text-decoration:none;border:0;font:inherit;cursor:pointer}"
    ".btn.secondary{background:#fff;color:#1a1a1a;border:1px solid #c9c9c9}"
    ".btn[disabled]{opacity:.5;cursor:default}.muted{color:#5d6475;font-size:.9rem}"
    "li{margin:.3rem 0}</style>"
)


def _page(title: str, body: str, status_code: int = 200):
    return (f"<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
            f"initial-scale=1'><title>{html.escape(title)}</title>{_STYLE}{body}"), status_code


def _reopen(shop) -> str:
    if _is_wp(shop):
        return ("<p>This page has expired. Open <strong>WooCommerce → MiraQ Shopper → WhatsApp</strong> "
                "in your WordPress admin and click <strong>Connect WhatsApp</strong> again.</p>")
    return ("<p>This page has expired. Open <strong>MiraQ</strong> from your Shopify admin "
            "(<strong>Apps</strong>) and try again.</p>")


def _owner_shop(values):
    """(shop, None) for a valid owner token, else (None, reason)."""
    license_id = str(values.get("license") or "").strip()
    shop = f"{WP_PREFIX}{license_id}" if license_id else str(values.get("shop") or "").strip().lower()
    token = str(values.get("t") or "")
    if not shop or not merchant_session.verify(token, shop):
        return None, shop
    return shop, None


@whatsapp_connect_bp.route("/whatsapp/connect", methods=["GET"])
def whatsapp_connect_page():
    shop, bad = _owner_shop(request.args)
    if shop is None:
        return _page("Session expired", "<h1>Please open MiraQ again</h1>" + _reopen(bad), 403)
    if not is_offered(shop):
        return _page("Not found", "<h1>Page not found</h1>", 404)
    if not is_configured():
        logger.error("whatsapp connect: META_APP_ID / META_APP_SECRET / META_WHATSAPP_CONFIG_ID not set")
        return _page("Not available", "<h1>WhatsApp isn't available yet</h1>"
                     "<p>Please try again later.</p>", 503)

    who = {"license": shop[len(WP_PREFIX):]} if _is_wp(shop) else {"shop": shop}
    config = {
        "appId": META_APP_ID,
        "configId": WHATSAPP_CONFIG_ID,
        "version": META_GRAPH_VERSION,
        "complete": _url("whatsapp/complete"),
        "who": who,
        "t": request.args.get("t") or "",
        "admin": _wp_admin_url(shop) if _is_wp(shop) else "",
        "platform": "WordPress" if _is_wp(shop) else "Shopify",
    }
    # JSON inside a <script>: "</" escaped so nothing in it can end the tag.
    config_js = json.dumps(config).replace("</", "<\\/")
    body = (
        "<h1>Connect WhatsApp</h1>"
        "<div id='intro'><p>Connect the WhatsApp Business number your store already uses. "
        "You'll keep using the WhatsApp Business app on your phone, and MiraQ will answer "
        "customers who message that number.</p>"
        "<p>You'll need:</p><ul>"
        "<li>The <strong>WhatsApp Business app</strong> on your phone with your store's number</li>"
        "<li>A Facebook account to log in with</li></ul>"
        "<p><button class='btn' id='go' type='button' disabled>Continue with Facebook</button></p>"
        "<p class='muted'>Meta's window opens next. Follow its steps and scan the code with the "
        "WhatsApp Business app when asked.</p></div>"
        "<div id='result' hidden><h1 id='r-head'></h1><p id='r-text'></p>"
        "<p id='miraq-close-note' class='muted'>You can close this window and go back to MiraQ.</p>"
        "<p><button class='btn' type='button' id='close'>Close this window</button> "
        "<a class='btn secondary' id='back' hidden>Back to MiraQ</a></p></div>"
        f"<script>window.MIRAQ_WA={config_js};</script>"
        f"<script>{_PAGE_JS}</script>"
        "<script async defer crossorigin='anonymous' src='https://connect.facebook.net/en_US/sdk.js'></script>"
    )
    resp_body, code = _page("Connect WhatsApp", body)
    resp = make_response(resp_body, code)
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# The pop-up's script. Embedded Signup sends the chosen WABA / number in a
# message event (sessionInfoVersion 3) and the code in FB.login's callback, in
# either order; the code expires in 30 seconds, so it is posted as soon as it
# arrives, after a short wait for the session info.
_PAGE_JS = r"""
(function () {
  var C = window.MIRAQ_WA, info = {}, sent = false;
  var go = document.getElementById('go');
  function show(head, text, ok) {
    document.getElementById('intro').hidden = true;
    document.getElementById('result').hidden = false;
    document.getElementById('r-head').textContent = head;
    document.getElementById('r-text').textContent = text;
    var back = document.getElementById('back');
    if (C.admin) { back.href = C.admin; back.hidden = false; }
    if (ok && window.opener) { setTimeout(function () { window.close(); }, 2500); }
  }
  document.getElementById('close').onclick = function () {
    window.close();
    setTimeout(function () {
      if (!window.closed) {
        document.getElementById('miraq-close-note').textContent =
          "Your browser didn't let this page close itself. You can close this window now.";
      }
    }, 400);
  };
  window.addEventListener('message', function (event) {
    if (!/^https:\/\/([a-z0-9-]+\.)*facebook\.com$/.test(String(event.origin))) return;
    var data;
    try { data = JSON.parse(event.data); } catch (e) { return; }
    if (!data || data.type !== 'WA_EMBEDDED_SIGNUP') return;
    if (data.event === 'CANCEL' || data.event === 'ERROR') {
      if (!sent) show('WhatsApp wasn\'t connected',
        data.event === 'CANCEL' ? 'The setup was closed before it finished. You can try again any time.'
                                : 'Meta reported a problem: ' + ((data.data || {}).error_message || 'unknown error') + '. Please try again.', false);
      return;
    }
    info = data.data || {};
  });
  function post(code) {
    if (sent) return;
    sent = true;
    show('Connecting…', 'Finishing the connection with WhatsApp. This takes a few seconds.', false);
    var body = Object.assign({}, C.who, {t: C.t, code: code,
      waba_id: info.waba_id || '', phone_number_id: info.phone_number_id || ''});
    fetch(C.complete, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
      .then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (r) {
        if (r.status === 'connected') {
          show('✅ WhatsApp connected', (r.number || 'Your number') +
            (r.name ? ' (' + r.name + ')' : '') + ' is now connected to your store. Customers who message it will get answers from MiraQ.', true);
        } else {
          show('WhatsApp wasn\'t connected', r.message || 'Something went wrong. Please try again.', false);
        }
      })
      .catch(function () { show('WhatsApp wasn\'t connected', 'MiraQ couldn\'t be reached. Please try again.', false); });
  }
  window.fbAsyncInit = function () {
    FB.init({appId: C.appId, autoLogAppEvents: true, xfbml: true, version: C.version});
    go.disabled = false;
  };
  go.onclick = function () {
    FB.login(function (response) {
      var code = response && response.authResponse && response.authResponse.code;
      if (!code) {
        if (!sent && document.getElementById('result').hidden) {
          show('WhatsApp wasn\'t connected', 'The setup was closed before it finished. You can try again any time.', false);
        }
        return;
      }
      // Give the session info (WABA, number) a moment to arrive, within the code's 30 seconds.
      var waited = 0, timer = setInterval(function () {
        waited += 250;
        if (info.waba_id || waited >= 3000) { clearInterval(timer); post(code); }
      }, 250);
    }, {
      config_id: C.configId,
      response_type: 'code',
      override_default_response_type: true,
      extras: {setup: {}, featureType: 'whatsapp_business_app_onboarding', sessionInfoVersion: '3'}
    });
  };
})();
"""


# ── POST /whatsapp/complete ──────────────────────────────────────────────────

def _result(status_code: int, status_word: str, message: str = "", **extra):
    resp = jsonify({"status": status_word, "message": message, **extra})
    resp.headers["Cache-Control"] = "no-store"
    return resp, status_code


@whatsapp_connect_bp.route("/whatsapp/complete", methods=["POST"])
def whatsapp_complete():
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    shop, _ = _owner_shop(body)
    if shop is None:
        return _result(403, "expired", "This page has expired. Open MiraQ again and click Connect WhatsApp.")
    if not is_offered(shop) or not is_configured():
        return _result(404, "error", "WhatsApp isn't available for this store.")
    tenant = _tenant_for(shop)
    code = str(body.get("code") or "").strip()
    if tenant is None or not code:
        return _result(400, "error", "Something went wrong. Please try again.")

    # 1. The business token.
    ok, data = _graph("GET", "oauth/access_token", client_id=META_APP_ID,
                      client_secret=META_APP_SECRET, code=code)
    token = data.get("access_token") if ok else None
    if not token:
        return _result(502, "failed", "WhatsApp didn't finish the connection. Please try again.")

    # 2. The WABA and the number. Reading the WABA's numbers with this token
    #    is also the proof that the token covers it.
    waba_id = str(body.get("waba_id") or "").strip()
    if not waba_id.isdigit():
        wabas = _wabas_from_token(token)
        waba_id = wabas[0] if len(wabas) == 1 else ""
    if not waba_id:
        logger.warning(f"whatsapp complete: no single WABA for the token | shop={shop}")
        return _result(502, "failed", "Couldn't find your WhatsApp Business account. Please try again.")
    ok, data = _graph("GET", f"{waba_id}/phone_numbers",
                      fields="id,display_phone_number,verified_name", access_token=token)
    numbers = [n for n in (data.get("data") or []) if isinstance(n, dict) and n.get("id")] if ok else []
    wanted = str(body.get("phone_number_id") or "").strip()
    chosen = next((n for n in numbers if str(n["id"]) == wanted), None) if wanted else None
    if chosen is None and len(numbers) == 1:
        chosen = numbers[0]
    if chosen is None:
        logger.warning(f"whatsapp complete: number not found | shop={shop} waba={waba_id} "
                       f"numbers={len(numbers)} wanted={bool(wanted)}")
        return _result(502, "failed", "Couldn't find the WhatsApp number you connected. Please try again.")
    phone_id = str(chosen["id"])
    number = str(chosen.get("display_phone_number") or "").strip()
    name = str(chosen.get("verified_name") or "").strip()
    label = number or phone_id

    # 3. Never take a number from another store.
    taken = ChannelConnection.query.filter_by(channel=_CHANNEL, external_account_id=phone_id).first()
    if taken is not None and taken.tenant_id != tenant.tenant_id:
        logger.warning(f"whatsapp complete: number belongs to another store | shop={shop} number={phone_id}")
        return _result(409, "taken", f"{label} is connected to another store. Disconnect it there first, then try again.",
                       number=number)

    # 4. Webhooks for this WABA.
    ok, data = _graph("POST", f"{waba_id}/subscribed_apps", access_token=token)
    if not ok or not data.get("success"):
        return _result(502, "failed", f"WhatsApp didn't allow MiraQ to receive {label}'s messages. "
                                      "Try again, and accept all the permissions you're asked for.",
                       number=number)

    # 5. Coexistence: sync contacts and history once (Meta requires it within 24 hours).
    for sync_type in _SYNC_TYPES:
        ok, _ = _graph("POST", f"{phone_id}/smb_app_data", messaging_product="whatsapp",
                       sync_type=sync_type, access_token=token)
        logger.info(f"whatsapp complete: {sync_type} requested={ok} | number={phone_id}")

    # 6. One number per store: drop the store's other WhatsApp rows.
    for other in ChannelConnection.query.filter_by(tenant_id=tenant.tenant_id, channel=_CHANNEL).all():
        if other.external_account_id != phone_id:
            if other.business_account_id != waba_id:
                unsubscribe(other)
            db.session.delete(other)
    row = taken or ChannelConnection(tenant_id=tenant.tenant_id, channel=_CHANNEL, external_account_id=phone_id)
    if taken is None:
        db.session.add(row)
    row.status = "active"
    row.login_type = _LOGIN_TYPE
    row.business_account_id = waba_id
    row.phone_display = number or None
    row.display_name = name or number or None
    row.set_access_token(token)
    row.token_expires_at = None
    db.session.commit()
    logger.info(f"✅ whatsapp connected | tenant={tenant.tenant_id} shop={shop} number={phone_id} waba={waba_id}")
    return _result(200, "connected", number=number, name=name)
