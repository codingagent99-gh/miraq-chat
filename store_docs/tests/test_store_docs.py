"""
Tests for reading and keeping the store's own Shipping / Returns / FAQ pages
(store_docs/: parse, storage, fetch). Answering from them is doc_routing's job;
see doc_routing/tests.

fixtures/*.html are sample page bodies in the usual WordPress shapes:
Gutenberg headings + list (returns), Elementor bold-line "headings" + table +
loose text (shipping), Yoast FAQ block, and a mix of <details>, Elementor
accordion, heading questions and Q:/A: paragraphs (faq_mixed).

The repo's conftest.py loads a live store for every test, so run with:

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest store_docs/tests
"""

import os

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import pytest
from flask import Flask, g

from store_docs import fetch, storage
from store_docs.parse import page_blocks, parse_page

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def _html(name):
    with open(os.path.join(FIX, name + ".html"), encoding="utf-8") as f:
        return f.read()


def _doc(kind, fixture, title, url):
    body = parse_page(_html(fixture), title)
    return {"kind": kind, "page_id": hash(fixture) % 1000 + 1, "title": title, "url": url,
            "modified_gmt": "2026-11-30 10:00:00", **body}


@pytest.fixture(scope="module")
def docs():
    return [
        _doc("returns", "returns", "Refund and Returns Policy", "https://shop.test/refund_returns/"),
        _doc("shipping", "shipping", "Shipping", "https://shop.test/shipping/"),
        _doc("faq", "faq_mixed", "FAQ", "https://shop.test/faq/"),
    ]


# ── parsing ──────────────────────────────────────────────────────────────────

def test_returns_page_sections():
    p = parse_page(_html("returns"), "Returns")
    assert [s["title"] for s in p["sections"]] == [
        "Returns", "Return window", "Damaged or wrong items", "Refunds", "Exchanges"]
    assert p["sections"][3]["paragraphs"][0].startswith("- Refunds go back")
    assert "tracking" not in str(p)          # <script> skipped
    assert p["faq"] == []


def test_shipping_page_bold_headings_table_and_loose_text():
    p = parse_page(_html("shipping"), "Shipping")
    titles = [s["title"] for s in p["sections"]]
    assert titles == ["Delivery areas", "Delivery time", "Delivery charges", "Cash on delivery"]
    assert "- Below ₹10,000 – ₹500" in p["sections"][2]["paragraphs"][0]
    assert p["sections"][3]["paragraphs"] == ["Cash on delivery is available for orders up to ₹25,000."]


@pytest.mark.parametrize("fixture,questions", [
    ("faq_yoast", ["Do you offer installation?", "Can I get samples before ordering?",
                   "How much extra tile should I order?"]),
    ("faq_mixed", ["Do you have a showroom?", "Can I pay in instalments?", "How do I clean matte tiles?",
                   "Are your tiles frost resistant?", "Do you sell grout?", "What is the warranty?"]),
])
def test_faq_formats(fixture, questions):
    p = parse_page(_html(fixture), "FAQ")
    assert [q["question"] for q in p["faq"]] == questions
    assert all(q["answer"] for q in p["faq"])
    if fixture == "faq_mixed":
        by_q = {q["question"]: q["answer"] for q in p["faq"]}
        assert by_q["Do you sell grout?"] == ["Yes, we stock grout and adhesive in 12 colours."]
        assert by_q["What is the warranty?"] == ["Porcelain tiles carry a 10-year manufacturing warranty."]


def test_odd_html_never_raises():
    assert parse_page("", "X") == {"sections": [], "faq": []}
    assert parse_page("<div><p>Unclosed <b>bold <i>text", "X")["sections"][0]["paragraphs"] == ["Unclosed bold text"]
    assert page_blocks("<p>a</p></div></div><p>b</p>") == [("p", "a", 0), ("p", "b", 0)]


def test_page_without_headings_is_one_section():
    p = parse_page("<p>We ship everywhere in India.</p><p>Orders over ₹5,000 ship free.</p>", "Shipping")
    assert p["sections"] == [{"title": "Shipping", "heading": None,
                              "paragraphs": ["We ship everywhere in India.", "Orders over ₹5,000 ship free."]}]


# ── storage + fetch (SQLite stands in for the store's Postgres DB) ───────────

class _Registry:
    def __init__(self, engine):
        self.engine = engine

    def get_engine(self, db_name):
        return self.engine


class _Tenant:
    def __init__(self):
        self.db_name = "store_test"
        self.license_id = "L1"
        self.ecommerce_backend = "woocommerce"
        self.wp_base_url = "https://shop.test"
        self.features = {}


@pytest.fixture()
def store_db(monkeypatch):
    from sqlalchemy import create_engine
    import store_registry
    engine = create_engine("sqlite://")
    monkeypatch.setattr(store_registry, "get_engine_registry", lambda: _Registry(engine))
    storage._ensured.discard("store_test")
    yield _Tenant()
    storage._ensured.discard("store_test")


def test_storage_roundtrip(store_db, docs):
    assert storage.load_documents(store_db) == [] and storage.signature(store_db) == ()
    storage.replace_documents(store_db, docs)
    got = {d["kind"]: d for d in storage.load_documents(store_db)}
    assert set(got) == {"shipping", "returns", "faq"}
    assert got["faq"]["faq"][0]["question"] == "Do you have a showroom?"
    sig = storage.signature(store_db)
    storage.replace_documents(store_db, docs[:1])
    assert storage.signature(store_db) != sig                            # doc_routing rebuilds on this
    assert [d["kind"] for d in storage.load_documents(store_db)] == ["returns"]


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        import json
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _route_payload():
    return {"version": 1, "pages": [
        {"kinds": ["shipping", "returns"], "id": 7, "title": "Shipping & Returns",
         "url": "https://shop.test/shipping-returns/", "modified_gmt": "2026-11-30 10:00:00",
         "content": _html("returns") + _html("shipping")},
        {"kinds": ["faq"], "id": 9, "title": "FAQ", "url": "https://shop.test/faq/",
         "modified_gmt": "2026-11-29 09:00:00", "content": _html("faq_yoast")},
        {"kinds": ["bogus"], "id": 3, "title": "x", "url": "https://shop.test/x", "content": ""},
    ]}


@pytest.fixture()
def fake_plugin(monkeypatch, store_db):
    import http_profiles
    import widget_branding
    calls = {"n": 0, "resp": _Resp(200, _route_payload()), "parsed": 0}
    monkeypatch.setattr(http_profiles, "send", lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1), calls["resp"])[1])
    monkeypatch.setattr(widget_branding, "_http_state_for", lambda t: None)
    monkeypatch.setattr(fetch, "_mark_checked", lambda t, kinds: t.features.update(
        {"store_docs": {"checked_at": "2026-12-01T00:00:00+00:00", "kinds": kinds}}))
    real_parse = fetch.parse_page

    def counting_parse(html, title):
        calls["parsed"] += 1
        return real_parse(html, title)
    monkeypatch.setattr(fetch, "parse_page", counting_parse)
    return calls


def test_fetch_shared_page_parsed_once_and_unchanged_pages_reused(fake_plugin, store_db):
    assert fetch.fetch_and_store_store_docs(store_db, "push") is True
    got = {d["kind"]: d for d in storage.load_documents(store_db)}
    assert set(got) == {"shipping", "returns", "faq"} and got["shipping"]["page_id"] == 7
    assert fake_plugin["parsed"] == 2                    # shared page parsed once + FAQ
    assert store_db.features["store_docs"]["kinds"] == ["faq", "returns", "shipping"]
    assert fetch.fetch_and_store_store_docs(store_db, "sweep") is True
    assert fake_plugin["parsed"] == 2                    # nothing changed: no re-parse


def test_fetch_removes_unpicked_and_handles_old_plugin(fake_plugin, store_db):
    fetch.fetch_and_store_store_docs(store_db)
    fake_plugin["resp"] = _Resp(200, {"version": 1, "pages": []})
    assert fetch.fetch_and_store_store_docs(store_db) is True
    assert storage.load_documents(store_db) == []
    fake_plugin["resp"] = _Resp(404, {})
    assert fetch.fetch_and_store_store_docs(store_db) is False
    assert store_db.features["store_docs"]["kinds"] == []


def test_fetch_failure_keeps_old_documents(fake_plugin, store_db):
    fetch.fetch_and_store_store_docs(store_db)
    fake_plugin["resp"] = _Resp(500, {})
    assert fetch.fetch_and_store_store_docs(store_db) is False
    assert len(storage.load_documents(store_db)) == 3


def test_staleness(store_db):
    assert fetch.is_store_docs_stale(store_db)
    store_db.features = {"store_docs": {"checked_at": "2999-01-01T00:00:00+00:00"}}
    assert not fetch.is_store_docs_stale(store_db)
    store_db.ecommerce_backend = "shopify"
    store_db.features = {}
    assert not fetch.is_store_docs_stale(store_db)


def test_privacy_kind_is_accepted():
    """The plugin's Store Info tab has a Privacy policy picker (1.0.14+)."""
    from store_docs.fetch import _valid_pages, build_documents
    with open(os.path.join(FIX, "returns.html"), encoding="utf-8") as f:
        html = f.read()
    payload = {"version": 1, "pages": [{"kinds": ["privacy", "unknown"], "id": 3,
                                        "url": "https://shop.test/privacy-policy/", "title": "Privacy Policy",
                                        "modified_gmt": "2026-12-01 10:00:00", "content": html}]}
    pages = _valid_pages(payload)
    assert pages[0]["kinds"] == ["privacy"]                     # unknown kinds are dropped
    assert [d["kind"] for d in build_documents(pages, [])] == ["privacy"]
