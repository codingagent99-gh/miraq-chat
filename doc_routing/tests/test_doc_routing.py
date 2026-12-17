"""
Tests for document routing (doc_routing/, handlers/document_handler.py, the
chat/channel/translation hooks).

The real embedding model can't run here, so a stand-in embedder is used: each
word hashed to a direction, summed, normalised. It understands no meaning,
only shared words — enough to test that the plumbing, calibration, decisions,
replies and fail-safes behave. How well the REAL model routes real questions
is measured on the server with doc_routing/eval_routing.py.

The repo's conftest.py loads a live store for every test, so run with:

    ECOMMERCE_BACKEND=woocommerce python -m pytest -q --noconftest doc_routing/tests
"""

import json
import logging
import os
from dataclasses import replace
import time
import zipfile
import zlib
from types import SimpleNamespace

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

import numpy as np
import pytest
from flask import Flask, g

from doc_routing import calibrate as cal_mod
from doc_routing import choice, config, context, miraq_docs, more, pick, route, tiebreak
from doc_routing.index import CatalogIndex, DocIndex, catalog_phrases
from doc_routing.units import miraq_units, store_units
from handlers import document_handler as H
from policy_search import document
from policy_search import source as src_mod
from policy_search.match import split_pieces, tokens
from store_docs.parse import parse_page
from utils import embed_client

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
POLICY_HTML = os.path.join(ROOT, "policy_search", "tests", "fixtures", "sample_policy.html")
STORE_FIX = os.path.join(ROOT, "store_docs", "tests", "fixtures")


# ── stand-in embedder ────────────────────────────────────────────────────────

DIM = 384

# Real models largely ignore filler words; a bag of hashed words would be
# dominated by them, so the stand-in drops them. (Test double only.)
_FILLER = frozenset("a an the do does did you your i my me we our is are am be can how what "
                    "which who when where why of to in on for at it this that with and or".split())


def _stem(t):
    for suf in ("ing", "es", "s"):
        if len(t) > 4 and t.endswith(suf):
            return t[: -len(suf)]
    return t


def fake_embed(texts, bulk=False, query=False):
    out = np.zeros((len(texts), DIM), dtype="float32")
    for i, t in enumerate(texts):
        for w in tokens(t):
            if w in _FILLER:
                continue
            rng = np.random.default_rng(zlib.crc32(_stem(w).encode()))
            out[i] += rng.standard_normal(DIM).astype("float32")
        n = np.linalg.norm(out[i])
        out[i] = out[i] / n if n else out[i]
    return out


@pytest.fixture(autouse=True)
def _embedder(monkeypatch):
    calls = {"n": 0}

    def counting(texts, bulk=False, query=False):
        calls["n"] += 1
        return fake_embed(texts, bulk, query)
    monkeypatch.setattr(embed_client, "embed", counting)
    embed_client.reset_for_tests()
    context.reset_for_tests()
    yield calls
    context.reset_for_tests()


_REAL_PICK = pick.pick


@pytest.fixture(autouse=True)
def _no_pick(monkeypatch):
    """No real Mistral call for the passage pick: by default it is 'unavailable'
    (the best-scoring passage is quoted, as before). Tests that need it set their own."""
    monkeypatch.setattr(pick, "pick", lambda message, units: None)
    pick._cache.clear()
    yield
    pick._cache.clear()


# ── fixtures: our policy, a store's pages, a tile catalog ────────────────────

@pytest.fixture(scope="module")
def policy_doc():
    with open(POLICY_HTML, encoding="utf-8") as f:
        blocks, full = src_mod.blocks_from_html(f.read())
    return document.parse_policy(src_mod.build_policy(blocks, full, "https://example.com/privacy/"))


def _page(kind, fixture, title, url):
    with open(os.path.join(STORE_FIX, fixture + ".html"), encoding="utf-8") as f:
        body = parse_page(f.read(), title)
    return {"kind": kind, "page_id": 1, "title": title, "url": url,
            "modified_gmt": "2026-11-30 10:00:00", **body}


@pytest.fixture(scope="module")
def store_rows():
    return [
        _page("returns", "returns", "Refund and Returns Policy", "https://shop.test/refund_returns/"),
        _page("shipping", "shipping", "Shipping", "https://shop.test/shipping/"),
        _page("faq", "faq_mixed", "FAQ", "https://shop.test/faq/"),
    ]


@pytest.fixture(scope="module")
def units(policy_doc, store_rows):
    md = miraq_docs.MiraqDoc(key="privacy_policy", title="MiraQ privacy policy", doc=policy_doc)
    return miraq_units([md]) + store_units(store_rows)


CATEGORIES = ["Floor Tiles", "Wall Tiles", "Bathroom Tiles", "Kitchen Tiles", "Outdoor Tiles",
              "Mosaic Tiles", "Marble Look", "Wood Look Planks"]
TERMS = ["Matte", "Glossy", "Satin", "Blue", "White", "Grey", "Beige", "Black", "600x600", "300x600",
         "Porcelain", "Ceramic", "Vitrified"]
PRODUCTS = [f"{c} {t} {n}" for n, (c, t) in enumerate(
    [(c, t) for c in ("Ansel", "Carrara", "Oslo", "Terra", "Nova", "Slate") for t in
     ("Matte Floor Tile", "Glossy Wall Tile", "Porcelain Plank", "Mosaic Sheet")])]


class FakeLoader:
    def __init__(self, products=PRODUCTS):
        self.categories = [{"name": c} for c in CATEGORIES]
        self.tags = [{"name": "Anti-skid"}, {"name": "New arrival"}]
        self.attribute_by_key = {"pa_finish": SimpleNamespace(terms=[SimpleNamespace(name=t) for t in TERMS])}
        self.products_newest_first = [(i, {"name": p}) for i, p in enumerate(products)]
        self._last_loaded = 1.0


@pytest.fixture()
def tenant(monkeypatch, store_rows):
    import store_docs.storage as storage
    state = {"rows": store_rows, "sig": _sig(store_rows, "t1")}
    monkeypatch.setattr(storage, "signature", lambda t: state["sig"])
    monkeypatch.setattr(storage, "load_documents", lambda t: state["rows"])
    monkeypatch.setattr(miraq_docs, "load_miraq_docs", lambda: [])
    t = SimpleNamespace(db_name="store_test", license_id="L1", features={"doc_routing": "on"})
    t._state = state
    return t


def _sig(rows, stamp):
    """What store_docs.storage.signature() returns: (kind, fetched_at) per page."""
    return tuple((r["kind"], stamp) for r in rows)


def _rebuilt(tenant, loader, timeout=10.0):
    """The context once the rebuild for the store's current documents is done."""
    end = time.time() + timeout
    while time.time() < end:
        ctx = context.get_context(tenant, loader)
        c = context._contexts.get("store_test")
        if ctx is not None and c is not None and not c.building and c.doc_key == (tenant._state["sig"],):
            return ctx
        time.sleep(0.02)
    raise AssertionError("context was never rebuilt")


def _build_finished(timeout=10.0):
    """The store's context once its background build has stopped (a slow
    server can take well over a fixed sleep)."""
    end = time.time() + timeout
    while time.time() < end:
        c = context._contexts.get("store_test")
        if c is not None and not c.building:
            return c
        time.sleep(0.02)
    raise AssertionError("build never finished")


def _ready(tenant, loader, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        ctx = context.get_context(tenant, loader)
        if ctx is not None:
            return ctx
        time.sleep(0.02)
    raise AssertionError("context never became ready")


@pytest.fixture()
def built(units):
    docs = DocIndex.build(units)
    catalog = CatalogIndex.build(FakeLoader())
    return docs, catalog, cal_mod.calibrate(docs, catalog)


# ── units and links ──────────────────────────────────────────────────────────

def test_units_cover_sections_and_faq(units):
    keys = [u.key for u in units]
    assert any(k.startswith("miraq:privacy_policy:") for k in keys)
    assert any(k.startswith("store:faq:q") for k in keys)
    faq = next(u for u in units if u.is_faq and u.title == "What is the warranty?")
    assert faq.link == "https://shop.test/faq/#:~:text=What%20is%20the%20warranty%3F"
    retention = next(u for u in units if u.key == "miraq:privacy_policy:7")
    assert "#:~:text=7.%20Data%20retention" in retention.link


def test_catalog_phrases_general_first_and_capped():
    ph = catalog_phrases(FakeLoader(), limit=10)
    assert ph[:len(CATEGORIES)] == CATEGORIES and len(ph) == 10
    assert len(catalog_phrases(FakeLoader())) == len(CATEGORIES) + 2 + len(TERMS) + len(PRODUCTS)


# ── calibration: learned from the store's own data ───────────────────────────

def test_calibration_is_learned_and_bounded(built):
    _, _, cal = built
    assert cal is not None
    assert config.CAL_BAND_MIN <= cal.band <= config.CAL_BAND_MAX
    assert -1.0 <= cal.floor <= 1.0 and -2.0 <= cal.threshold <= 2.0
    assert cal.accuracy >= 0.8          # our docs and a tile catalog are easy to tell apart
    assert cal.n_doc > 20 and cal.n_shop == len(catalog_phrases(FakeLoader()))


def test_calibration_changes_with_the_catalog(units):
    docs = DocIndex.build(units)
    a = cal_mod.calibrate(docs, CatalogIndex.build(FakeLoader()))
    b = cal_mod.calibrate(docs, CatalogIndex.build(FakeLoader(products=[
        "Return Policy Planner Notebook", "Shipping Box Large", "Refund Voucher Card"])))
    assert (a.threshold, a.band, a.floor) != (b.threshold, b.band, b.floor)


def test_too_little_data_means_no_calibration(units):
    docs = DocIndex.build(units)
    tiny = CatalogIndex.build(FakeLoader(products=[]).__class__(products=[]))
    tiny.phrases, tiny.vectors = tiny.phrases[:3], tiny.vectors[:3]
    assert cal_mod.calibrate(docs, tiny) is None


# ── decision rule ────────────────────────────────────────────────────────────

CAL = cal_mod.Calibration(threshold=0.0, band=0.05, floor=0.2, accuracy=1.0, n_doc=10, n_shop=10)


@pytest.mark.parametrize("d,s,hits,expected", [
    (0.10, 0.15, False, "neither"),       # close to nothing we have
    (0.70, 0.30, False, "document"),
    (0.70, 0.30, True, "both"),           # classifier also found catalog things
    (0.70, 0.10, True, "document"),       # ...but the catalog side is below the floor
    (0.30, 0.70, False, "products"),
    (0.52, 0.50, False, "unsure"),        # inside the band -> tie-breaker
])
def test_decide(d, s, hits, expected):
    assert route.decide(d, s, CAL, hits) == expected


# ── finding the passage ──────────────────────────────────────────────────────

@pytest.mark.parametrize("q,key", [
    ("how long do you keep chat history", "miraq:privacy_policy:7"),
    ("what is the warranty", "store:faq:"),
    ("do you have a showroom", "store:faq:"),
])
def test_best_passage(built, q, key):
    docs, _, _ = built
    m = docs.best(q, fake_embed([q])[0])
    assert m is not None and m.unit.key.startswith(key), (q, m and m.unit.key)
    first, last, _ = m.span
    assert 0 <= first <= last < len(m.pieces)                       # one continuous run of pieces
    assert len(m.top_titles) <= 3 and f"{m.unit.doc_title}: {m.unit.title}" in m.top_titles


# ── route_documents: the chat step ───────────────────────────────────────────

@pytest.fixture()
def app():
    return Flask(__name__)


def _conv():
    return SimpleNamespace(id="c-1", context_data={})


def _call(app, tenant, loader, message, *, mode="on", intent=None, entities=None, confidence=0.3,
          flow_state=None, conv=None):
    from conversation_flow import FlowState
    from models import Intent
    tenant.features = {"doc_routing": mode}
    with app.test_request_context():
        g.tenant, g.tenant_features = tenant, dict(tenant.features)
        resp = route.route_documents(
            tenant=tenant, store_loader=loader, conversation=conv or _conv(), message=message,
            intent=intent or Intent.PRODUCT_SEARCH, entities=entities or SimpleNamespace(),
            confidence=confidence, flow_state=flow_state or FlowState.IDLE, page=1, start_time=time.time())
        return None if resp is None else resp[0].get_json()


def test_off_does_nothing_at_all(app, tenant, _embedder):
    assert _call(app, tenant, FakeLoader(), "how long do you keep chat history", mode="off") is None
    assert _embedder["n"] == 0                    # not even an embedding call


def test_unknown_mode_is_off(app, tenant, _embedder):
    assert _call(app, tenant, FakeLoader(), "how long do you keep chat history", mode="yes") is None
    assert _embedder["n"] == 0


def test_first_message_stands_aside_until_index_is_ready(app, tenant, monkeypatch):
    """A first build slower than the chat's short wait (FIRST_BUILD_WAIT_S)."""
    _slow_build(monkeypatch, 0.5)
    monkeypatch.setattr(context, "FIRST_BUILD_WAIT_S", 0.05)
    loader = FakeLoader()
    assert _call(app, tenant, loader, "what is the warranty") is None   # build started
    _ready(tenant, loader)
    data = _call(app, tenant, loader, "what is the warranty")
    assert data["intent"] == "document_question"


def test_document_answer(app, tenant):
    loader = FakeLoader()
    _ready(tenant, loader)
    data = _call(app, tenant, loader, "what is the warranty")
    meta = data["metadata"]
    assert data["intent"] == "document_question" and data["products"] == []
    assert meta["verbatim"] in data["bot_message"]
    assert data["bot_message"].startswith("Here's the answer from the store's FAQ:")
    assert meta["document"]["button"]["url"] in data["bot_message"]


def test_shopping_message_is_left_alone(app, tenant):
    loader = FakeLoader()
    _ready(tenant, loader)
    assert _call(app, tenant, loader, "show me matte floor tiles") is None


def test_shadow_logs_but_never_answers(app, tenant, caplog):
    loader = FakeLoader()
    _ready(tenant, loader)
    chat_log = logging.getLogger("miraq_chat")
    chat_log.addHandler(caplog.handler)
    try:
        with caplog.at_level("INFO", logger="miraq_chat"):
            assert _call(app, tenant, loader, "what is the warranty", mode="shadow") is None
    finally:
        chat_log.removeHandler(caplog.handler)
    assert any("DocRoute[shadow]: document" in r.getMessage() for r in caplog.records)


def test_actions_and_flows_are_never_touched(app, tenant, _embedder):
    from conversation_flow import FlowState
    from models import Intent
    loader = FakeLoader()
    _ready(tenant, loader)
    before = _embedder["n"]
    assert _call(app, tenant, loader, "what is the warranty", intent=Intent.ADD_TO_CART, confidence=0.9) is None
    assert _call(app, tenant, loader, "what is the warranty", flow_state=FlowState.AWAITING_QUANTITY) is None
    assert _embedder["n"] == before               # skipped before any work
    # a LOW-confidence action guess is still checked against the documents
    assert _call(app, tenant, loader, "what is the warranty", intent=Intent.ADD_TO_CART,
                 confidence=0.3)["intent"] == "document_question"


def test_fits_both_asks_the_shopper(app, tenant, monkeypatch):
    import sqlalchemy.orm.attributes as sa_attr
    monkeypatch.setattr(sa_attr, "flag_modified", lambda obj, key: None)
    loader = FakeLoader()
    _ready(tenant, loader)
    conv = _conv()
    q = "what is the warranty on porcelain tiles"
    data = _call(app, tenant, loader, q,
                 entities=SimpleNamespace(target_category_slugs=["porcelain"]), conv=conv)
    assert data["flow_state"] == H.FLOW_STATE_CHOICE
    assert data["suggestions"] == [H.CHOICE_DOCUMENT, H.CHOICE_PRODUCTS, H.CHOICE_OTHER]
    stash = conv.context_data[choice.STASH_KEY]
    assert stash["message"] == q and "verbatim" in stash["answer"]["metadata"]


def test_unsure_goes_to_tiebreaker(app, tenant, monkeypatch):
    loader = FakeLoader()
    ctx = _ready(tenant, loader)
    seen = {}
    monkeypatch.setattr(route, "decide", lambda d, s, cal, hits: "unsure")

    def fake_tb(message, titles, phrases):
        seen.update(message=message, titles=titles, phrases=phrases)
        return "document"
    monkeypatch.setattr(tiebreak, "tiebreak", fake_tb)
    data = _call(app, tenant, loader, "what is the warranty")
    assert data["intent"] == "document_question"
    assert seen["titles"] and seen["phrases"]           # built from what matched, not a fixed list
    tiebreak._cache.clear()   # verdicts are remembered per message (next test)
    monkeypatch.setattr(tiebreak, "tiebreak", lambda *a: None)
    assert _call(app, tenant, loader, "what is the warranty") is None   # LLM off/failed -> shopping


def test_tiebreak_verdict_is_remembered(app, tenant, monkeypatch):
    """The same message gets the same route: one LLM call, any letter case."""
    loader = FakeLoader()
    _ready(tenant, loader)
    tiebreak._cache.clear()
    monkeypatch.setattr(route, "decide", lambda d, s, cal, hits: "unsure")
    calls = []

    def fake_tb(message, titles, phrases):
        calls.append(message)
        return "document"
    monkeypatch.setattr(tiebreak, "tiebreak", fake_tb)
    first = _call(app, tenant, loader, "what is the warranty")
    again = _call(app, tenant, loader, "What is  the WARRANTY")
    assert first["intent"] == again["intent"] == "document_question"
    assert calls == ["what is the warranty"]
    monkeypatch.setattr(tiebreak, "tiebreak", lambda *a: None)   # a failed call is never remembered
    tiebreak._cache.clear()
    assert _call(app, tenant, loader, "is it waterproof") is None
    monkeypatch.setattr(tiebreak, "tiebreak", fake_tb)
    assert _call(app, tenant, loader, "is it waterproof")["intent"] == "document_question"


def test_embedding_service_down_means_normal_flow(app, tenant, monkeypatch):
    loader = FakeLoader()
    _ready(tenant, loader)
    monkeypatch.setattr(embed_client, "embed_query", lambda text: None)
    assert _call(app, tenant, loader, "what is the warranty") is None


def test_any_error_means_normal_flow(app, tenant, monkeypatch):
    loader = FakeLoader()
    _ready(tenant, loader)
    monkeypatch.setattr(route, "decide", lambda *a: 1 / 0)
    assert _call(app, tenant, loader, "what is the warranty") is None


def test_rebuilds_when_store_documents_change(app, tenant):
    loader = FakeLoader()
    _ready(tenant, loader)
    tenant._state["rows"] = tenant._state["rows"][:1]           # only the returns page left
    tenant._state["sig"] = _sig(tenant._state["rows"], "t2")
    ctx = context.get_context(tenant, loader)
    assert ctx is not None                                      # the previous index keeps answering…
    hidden = {ctx.docs.units[i].key.split(":")[1] for i in ctx.hidden_units}
    assert hidden == {"shipping", "faq"}                        # …minus the removed pages, at once
    ctx = _rebuilt(tenant, loader)
    assert not ctx.hidden_units
    assert not any(u.key.startswith(("store:faq", "store:shipping")) for u in ctx.docs.units)


def test_edit_keeps_answering_from_previous_index(app, tenant):
    loader = FakeLoader()
    _ready(tenant, loader)
    tenant._state["sig"] = _sig(tenant._state["rows"], "t2")    # same pages, newer versions
    ctx = context.get_context(tenant, loader)
    assert ctx is not None and not ctx.hidden_units             # no gap while it rebuilds
    _rebuilt(tenant, loader)


def test_deleted_document_is_never_quoted_while_rebuilding(app, tenant, monkeypatch):
    loader = FakeLoader()
    _ready(tenant, loader)
    data = _call(app, tenant, loader, "what is the warranty")
    assert data["metadata"]["document"]["passage"].startswith("store:faq")
    monkeypatch.setattr(context, "_build", lambda *a, **k: None)   # the rebuild never finishes
    tenant._state["rows"] = [r for r in tenant._state["rows"] if r["kind"] != "faq"]
    tenant._state["sig"] = _sig(tenant._state["rows"], "t2")
    data = _call(app, tenant, loader, "what is the warranty")
    assert data is None or not data["metadata"]["document"]["passage"].startswith("store:faq")


def test_failed_rebuild_keeps_previous_index(app, tenant, monkeypatch):
    loader = FakeLoader()
    _ready(tenant, loader)
    monkeypatch.setattr(embed_client, "embed", lambda texts, bulk=False, query=False: None)
    tenant._state["sig"] = _sig(tenant._state["rows"], "t2")
    context.get_context(tenant, loader)
    c = _build_finished()
    assert c.retry_at > time.time()
    assert context.get_context(tenant, loader) is not None     # still answering from the old one


def test_refresh_starts_a_build_now(tenant):
    loader = FakeLoader()
    context.refresh(tenant, loader)
    assert _ready(tenant, loader) is not None


def test_refresh_does_nothing_when_routing_is_off(tenant):
    tenant.features = {"doc_routing": "off"}
    context.refresh(tenant, FakeLoader())
    assert "store_test" not in context._contexts


def test_warm_up_builds_stores_with_routing_on(tenant, monkeypatch):
    from types import SimpleNamespace as NS
    from contextlib import nullcontext
    import models

    class _Q:
        def filter_by(self, **kw):
            return self

        def order_by(self, *a):
            return self

        def all(self):
            return [NS(**{**vars(tenant), "created_at": 1}),
                    NS(db_name="other", license_id="L2", features={"doc_routing": "off"}, created_at=0)]

    fake_tenant = NS(query=_Q(), created_at=NS(desc=lambda: None))
    monkeypatch.setattr(models, "Tenant", fake_tenant, raising=False)
    loaders = []
    registry = NS(get_loader=lambda t: loaders.append(t.db_name) or FakeLoader())
    app = NS(app_context=nullcontext)
    context.warm_up(app, registry, delay_s=0)
    end = time.time() + 10
    while time.time() < end and not (context._contexts.get("store_test") and
                                     context._contexts["store_test"].ready):
        time.sleep(0.05)
    assert loaders == ["store_test"]                            # the store with routing off is skipped
    assert context._contexts["store_test"].ready


def test_failed_first_build_backs_off(tenant, monkeypatch):
    monkeypatch.setattr(embed_client, "embed", lambda texts, bulk=False, query=False: None)
    loader = FakeLoader()
    assert context.get_context(tenant, loader) is None
    ctx = _build_finished()
    assert ctx.retry_at > time.time()
    assert context.get_context(tenant, loader) is None and not ctx.building   # no new build yet


def _slow_build(monkeypatch, seconds):
    real = context._build

    def slow(*a, **k):
        time.sleep(seconds)
        real(*a, **k)
    monkeypatch.setattr(context, "_build", slow)


def test_first_message_waits_for_the_first_build(tenant, monkeypatch):
    """15 Dec 2026: right after a restart, the first message to reach a worker
    was skipped ("store index not ready yet") although its build finished 80 ms
    later. The chat now waits for a first build, briefly."""
    _slow_build(monkeypatch, 0.3)
    start = time.time()
    ctx = context.get_context(tenant, FakeLoader(), wait_s=2.0)
    assert ctx is not None and ctx.ready and time.time() - start < 2.0


def test_a_slow_first_build_is_not_waited_for_long(tenant, monkeypatch):
    _slow_build(monkeypatch, 1.0)
    start = time.time()
    assert context.get_context(tenant, FakeLoader(), wait_s=0.1) is None
    assert time.time() - start < 0.6                            # gives up on time, as before
    _build_finished()


def test_a_rebuild_is_never_waited_for(tenant, monkeypatch):
    loader = FakeLoader()
    _ready(tenant, loader)
    _slow_build(monkeypatch, 1.0)
    tenant._state["sig"] = _sig(tenant._state["rows"], "t2")
    start = time.time()
    assert context.get_context(tenant, loader, wait_s=2.0) is not None   # the old index answers
    assert time.time() - start < 0.5
    _build_finished()


def test_chat_routing_waits_for_the_first_build(app, tenant, monkeypatch):
    _slow_build(monkeypatch, 0.3)
    data = _call(app, tenant, FakeLoader(), "what is the warranty")
    assert data is not None and data["intent"] == "document_question"


# ── the shopper's answer to "which did you mean?" ────────────────────────────

def test_choice_resolution():
    answer = {"bot_message": "quote", "metadata": {}}
    ctx = choice.stash({}, "what is the warranty", answer)
    assert choice.resolve(" what IT says ", dict(ctx)) == ("document", answer)
    assert choice.resolve("Show products", dict(ctx)) == ("products", "what is the warranty")
    c = dict(ctx)
    assert choice.resolve("blue tiles", c) == ("other", None) and choice.STASH_KEY not in c
    assert choice.resolve("What it says", {}) == ("other", None)     # nothing stashed


# ── tie-breaker ──────────────────────────────────────────────────────────────

def test_tiebreak(monkeypatch):
    import app_config
    import llm_fallback
    sent = {}

    class FakeLLM:
        reply = '```json\n{"route": "Document"}\n```'

        def chat_completion(self, system, user):
            sent["user"] = user
            return {"content": FakeLLM.reply}
    monkeypatch.setattr(llm_fallback, "LLMClient", FakeLLM)
    monkeypatch.setattr(app_config, "LLM_FALLBACK_ENABLED", True)
    assert tiebreak.tiebreak("mail me at a@b.com about returns", ["Returns"], ["Floor Tiles"]) == "document"
    assert "a@b.com" not in sent["user"] and "Returns" in sent["user"] and "Floor Tiles" in sent["user"]
    FakeLLM.reply = '{"route": "maybe"}'
    assert tiebreak.tiebreak("x", [], []) is None
    FakeLLM.reply = "not json"
    assert tiebreak.tiebreak("x", [], []) is None
    monkeypatch.setattr(app_config, "LLM_FALLBACK_ENABLED", False)
    assert tiebreak.tiebreak("x", [], []) is None


# ── what to quote, in any document format (pick.py, match.py pieces) ─────────
#
# Stores' documents come in many shapes. Each shape stresses a different step:
# labelled lists (one item vs the whole list), unlabelled lists after an intro
# line, mostly prose, bold text used as sub-headings, mixed heading levels,
# question headings, Word tables and numbered lists, documents with no
# headings, very long paragraphs. Every parser gives the same
# sections -> paragraphs -> "- " lines shape, and these tests run the real
# parsers on each shape, so a fix for one shape can't quietly break another.

SHOPIFY_PRIVACY = ("privacy", "shopify_privacy", "Privacy policy", "https://shop.test/policies/privacy-policy")
WOO_REFUND = ("refunds", "woo_refund", "Refund and Returns Policy", "https://shop.test/refund_returns/")


@pytest.fixture(autouse=True)
def _no_flag_modified(monkeypatch):
    """Test conversations are plain objects, not SQLAlchemy rows."""
    import sqlalchemy.orm.attributes as sa_attr
    monkeypatch.setattr(sa_attr, "flag_modified", lambda obj, key: None)


@pytest.fixture()
def privacy_tenant(tenant):
    rows = tenant._state["rows"] + [_page(*SHOPIFY_PRIVACY), _page(*WOO_REFUND)]
    tenant._state.update(rows=rows, sig=_sig(rows, "p1"))
    return tenant


def _line(match, phrase):
    for i, p in enumerate(match.pieces):
        if phrase in p.text:
            return i
    raise AssertionError(f"{phrase!r} not in {match.unit.key}")


def _choose(heading, first=None, last=None, seen=None):
    """A stand-in for Mistral: quote `heading`'s pieces from the one containing
    `first` to the one containing `last` (both None: the scores' choice)."""
    def fake(message, matches):
        if seen is not None:
            seen.append([m.unit.heading for m in matches])
        for i, m in enumerate(matches):
            if m.unit.heading == heading:
                if first is None:
                    return pick.Pick("lines", i)
                return pick.Pick("lines", i, _line(m, first), _line(m, last or first))
        raise AssertionError(f"{heading!r} not among {[m.unit.heading for m in matches]}")
    return fake


def _ask(app, tenant, message, fake, conv=None, **kw):
    loader = FakeLoader()
    _ready(tenant, loader)
    import doc_routing.pick as pick_mod
    pick_mod_pick = pick_mod.pick
    try:
        pick_mod.pick = fake
        return _call(app, tenant, loader, message, conv=conv, **kw)
    finally:
        pick_mod.pick = pick_mod_pick


def _quote(data):
    return data["metadata"]["verbatim"]


# Shopify-style privacy policy: lists whose items start with a label

def test_contact_question_quotes_the_contact_section(app, privacy_tenant):
    seen = []
    data = _ask(app, privacy_tenant, "can you show me contact details",
                _choose("Contact", "help@tilehouse.test", seen=seen))
    assert data["intent"] == "document_question"
    assert "help@tilehouse.test" in _quote(data) and _quote(data).startswith("**Contact**")
    assert len(seen[0]) == 3 and "Contact" in seen[0]                 # Contact reached the top 3


def test_one_item_of_a_list_is_quoted_alone(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "what financial information do you collect from customers",
                _choose("Personal Information We Collect or Process", "Financial information"))
    q = _quote(data)
    assert "Financial information including credit card" in q and "other payment details" in q
    assert "Contact details" not in q and "Usage information" not in q
    assert "following categories of personal information:\n\n…\n\n- Financial" in q and q.endswith("\n\n…")


def test_whole_list_question_gets_every_item(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "what type of personal information do you collect from customers",
                _choose("Personal Information We Collect or Process", "By personal information", "Usage information"))
    q = _quote(data)
    for label in ("Contact details", "Financial information", "Account information", "Transaction information",
                  "Communications with us", "Device information", "Usage information"):
        assert f"- {label}" in q
    assert "…" not in q and "Show more" not in data["suggestions"]   # fits one reply


def test_lookalike_sections_are_told_apart(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "from where do you collect customers personal information",
                _choose("Personal Information Sources", "following sources", "partners or other third parties"))
    q = _quote(data)
    assert q.startswith("**Personal Information Sources**")
    assert all(s in q for s in ("Directly from you", "Automatically through the Services",
                                "From our service providers", "From our partners"))
    assert "Financial information" not in q


def test_security_question_gets_only_that_purpose(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "how do you use personal information for security and fraud prevention",
                _choose("How We Use Your Personal Information", "Security and Fraud Prevention"))
    q = _quote(data)
    assert "authenticate your account" in q and "secure our services" in q
    assert "Marketing and Advertising" not in q and "Provide, Tailor" not in q


def test_long_answer_continues_with_show_more(app, privacy_tenant):
    conv = _conv()
    data = _ask(app, privacy_tenant, "how do you use my personal information",
                _choose("How We Use Your Personal Information", "following purposes", "Legal Reasons"), conv=conv)
    assert data["suggestions"][0] == "Show more" and data["metadata"]["document"]["parts"] == 2
    assert len(_quote(data)) <= 1600 + 60 and "Read more" in data["bot_message"]
    pending = conv.context_data[more.STASH_KEY]
    assert pending["more"] and pending["chips"][0] == "Show more"
    nxt = _follow_up(app, privacy_tenant, conv, "show more")
    assert _quote(nxt).startswith("**How We Use Your Personal Information** (continued)")
    assert "Legal Reasons" in _quote(nxt) and "Show more" not in nxt["suggestions"]
    assert "Read more" in nxt["bot_message"] and more.STASH_KEY not in conv.context_data
    shown = _quote(data) + _quote(nxt)
    for purpose in ("Provide, Tailor", "Marketing and Advertising", "Security and Fraud Prevention",
                    "Communicating with You", "Legal Reasons"):
        assert shown.count(purpose) == 1                               # all of it, nothing twice


def _follow_up(app, tenant, conv, message):
    loader = FakeLoader()
    with app.test_request_context():
        g.tenant = tenant
        resp = more.resolve(tenant=tenant, store_loader=loader, conversation=conv,
                            user_context=dict(conv.context_data or {}), message=message,
                            page=1, start_time=time.time())
        return None if resp is None else resp[0].get_json()


def test_show_more_works_by_number_and_after_the_webhook_forgets(app, privacy_tenant):
    conv = _conv()
    _ask(app, privacy_tenant, "how do you use my personal information",
         _choose("How We Use Your Personal Information", "following purposes", "Legal Reasons"), conv=conv)
    nxt = _follow_up(app, privacy_tenant, conv, "1")              # Instagram's numbered list, typed
    assert nxt is not None and "(continued)" in _quote(nxt)


def test_anything_else_drops_the_offer(app, privacy_tenant):
    conv = _conv()
    _ask(app, privacy_tenant, "how do you use my personal information",
         _choose("How We Use Your Personal Information", "following purposes", "Legal Reasons"), conv=conv)
    assert _follow_up(app, privacy_tenant, conv, "show me blue floor tiles") is None
    assert more.STASH_KEY not in conv.context_data
    assert _follow_up(app, privacy_tenant, conv, "show more") is None    # nothing left to continue


def test_question_about_a_whole_document_gets_a_menu(app, privacy_tenant):
    conv = _conv()

    def whole(message, matches):
        return pick.Pick("document", next(i for i, m in enumerate(matches) if m.unit.doc_title == "Privacy policy"))
    data = _ask(app, privacy_tenant, "tell me about your privacy policy", whole, conv=conv)
    assert data["metadata"]["document"]["menu"] is True and "Which part" in data["bot_message"]
    chips = data["suggestions"]
    assert "Contact" in chips and "Personal Information Sources" in chips and len(chips) <= H.MENU_PAGE
    assert not any("Refund" in c for c in chips)                      # only that document's sections
    assert chips[0] == "Introduction" and "Privacy policy" not in chips   # opening part, titled as the doc
    intro = _follow_up(app, privacy_tenant, conv, "Introduction")
    assert _quote(intro).startswith("**Privacy policy**") and "Last updated" in _quote(intro)
    data = _ask(app, privacy_tenant, "tell me about your privacy policy", whole, conv=conv)
    chips = data["suggestions"]
    nxt = _follow_up(app, privacy_tenant, conv, "personal information sources")
    assert _quote(nxt).startswith("**Personal Information Sources**") and "From our partners" in _quote(nxt)
    data = _ask(app, privacy_tenant, "tell me about your privacy policy", whole, conv=conv)
    nxt = _follow_up(app, privacy_tenant, conv, str(chips.index("Contact") + 1))
    assert "help@tilehouse.test" in _quote(nxt)


BIG_POLICY = {
    "kind": "privacy", "page_id": 9, "title": "Privacy policy", "url": "https://shop.test/policies/privacy-policy",
    "modified_gmt": None, "faq": [],
    "sections": [{"title": "Privacy policy", "heading": "Privacy policy", "paragraphs": ["Last updated: today."]}]
    + [{"title": f"Topic {i:02d}", "heading": f"Topic {i:02d}",
        "paragraphs": [f"Topic {i:02d} explains how we handle the case number {i} for every shopper."]}
       for i in range(1, 14)],
}


def test_menu_shows_every_topic_a_page_at_a_time(app, tenant):
    """A 14-section policy (like the store's, 15 Dec): every topic reachable on
    every channel, 9 per page + "More topics" (a WhatsApp list holds 10 rows)."""
    rows = tenant._state["rows"] + [BIG_POLICY]
    tenant._state.update(rows=rows, sig=_sig(rows, "big"))
    conv = _conv()

    def whole(message, matches):
        return pick.Pick("document", next(i for i, m in enumerate(matches) if m.unit.doc_title == "Privacy policy"))
    first = _ask(app, tenant, "what is your privacy policy", whole, conv=conv)
    assert "covers 14 topics (1–9 shown)" in first["bot_message"]
    assert first["suggestions"][:2] == ["Introduction", "Topic 01"]
    assert len(first["suggestions"]) == H.MENU_PAGE + 1 and first["suggestions"][-1] == "More topics"
    second = _follow_up(app, tenant, conv, "More topics")
    assert "(10–14 of 14)" in second["bot_message"]
    assert second["suggestions"] == ["Topic 09", "Topic 10", "Topic 11", "Topic 12", "Topic 13"]
    shown = first["suggestions"][:-1] + second["suggestions"]
    assert len(shown) == 14 == len(set(shown))                        # every topic, none twice
    nxt = _follow_up(app, tenant, conv, "5")                         # a number counts on the page shown
    assert _quote(nxt).startswith("**Topic 13**")
    _ask(app, tenant, "what is your privacy policy", whole, conv=conv)
    nxt = _follow_up(app, tenant, conv, "topic 12")                  # a topic from page 2, typed on page 1
    assert _quote(nxt).startswith("**Topic 12**")


def test_menu_choice_for_a_deleted_document_carries_on(app, privacy_tenant):
    conv = _conv()
    conv.context_data = {more.STASH_KEY: {"menu": [{"title": "Gone", "key": "store:privacy:s99"}],
                                          "chips": ["Gone"]}}
    _ready(privacy_tenant, FakeLoader())
    assert _follow_up(app, privacy_tenant, conv, "Gone") is None


# WooCommerce-style refund page: prose, unlabelled lists after an intro line,
# bold sub-headings, an h3 among h2s, a question heading

def test_part_of_an_unlabelled_list_keeps_its_intro(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "can i return gift cards or free samples",
                _choose("Overview", "Gift cards", "Samples sent free"))
    q = _quote(data)
    assert "Additional non-returnable items:\n\n- Gift cards\n- Downloadable design guides\n- Samples sent free" in q
    assert q.endswith("…")                                            # the 4th item is left out, and marked


def test_bold_sub_headings_and_mixed_levels_are_their_own_passages(privacy_tenant):
    units = store_units(privacy_tenant._state["rows"])
    headings = [u.heading for u in units if u.key.startswith("store:refunds:")]
    assert {"Overview", "Refunds", "Late or missing refunds", "Sale items", "Exchanges",
            "Shipping returns", "Need help?"} <= set(headings)


def test_prose_answer_is_unchanged_without_the_llm(app, privacy_tenant):
    data = _ask(app, privacy_tenant, "can sale items be refunded", lambda m, ms: None)
    assert data["intent"] == "document_question"
    assert "Sale items cannot be refunded" in _quote(data) and "…" not in _quote(data)


# Word uploads: a numbered list, a table, no headings at all

def _docx_upload(path, items):
    """items: ("h", text) Heading 1 | ("p", text) | ("n", text) numbered | ("t", [[cells]...])."""
    out = []
    for kind, val in items:
        if kind == "t":
            rows = "".join("<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in r)
                           + "</w:tr>" for r in val)
            out.append(f"<w:tbl>{rows}</w:tbl>")
            continue
        ppr = {"h": '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>',
               "n": '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'}.get(kind, "")
        out.append(f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{val}</w:t></w:r></w:p>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml",
                   f'<?xml version="1.0"?><w:document {_NS}><w:body>{"".join(out)}</w:body></w:document>')
        z.writestr("word/styles.xml", _STYLES)
    return path.read_bytes()


def _upload_rows(tmp_path, name, items):
    from store_docs.uploads import parse_docx
    title, sections = parse_docx(_docx_upload(tmp_path / name, items), name)
    return {"kind": "upload:1", "title": title, "url": "", "sections": sections, "faq": []}


def test_word_table_row_keeps_its_header(tmp_path):
    row = _upload_rows(tmp_path, "delivery.docx", [
        ("h", "Delivery charges"), ("p", "Charges depend on your zone:"),
        ("t", [["Zone", "Days", "Charge"], ["Pune", "2", "Free"], ["Mumbai", "3", "200"], ["Delhi", "6", "900"]]),
        ("h", "Returns"), ("p", "Returns are collected by the same courier."),
    ])
    docs = DocIndex.build(store_units([row]))
    delhi = _line(docs.match_for(0), "Delhi")
    m = docs.match_for(0).with_run(delhi, delhi)
    body = H.answer_body(m)
    assert "Charges depend on your zone:\n\n- Zone – Days – Charge\n\n…\n\n- Delhi – 6 – 900" in _quote(body)
    assert "Read more" not in body["bot_message"]                     # an upload has no page to link


def test_word_numbered_list_is_searched_item_by_item(tmp_path):
    row = _upload_rows(tmp_path, "care.docx", [
        ("h", "Tile care"), ("p", "Follow these steps after laying:"),
        ("n", "Wait 24 hours before walking on the tiles."), ("n", "Seal natural stone within a week."),
        ("n", "Clean grout lines with a soft brush."),
    ])
    docs = DocIndex.build(store_units([row]))
    q = "how do i clean grout lines"
    m = docs.best(q, fake_embed([q])[0])
    assert [p.kind for p in m.pieces] == ["para", "item", "item", "item"]
    assert "Clean grout lines" in m.pieces[m.span[0]].text or "Clean grout lines" in m.pieces[m.span[1]].text


def test_word_document_without_headings_quotes_from_the_top(tmp_path):
    text = " ".join(f"Clause {i} says the buyer must check the boxes on delivery." for i in range(60))
    row = _upload_rows(tmp_path, "terms.docx", [("p", "Our terms of sale."), ("p", text)])
    units = store_units([row])
    assert len(units) == 1                                             # one section: nothing to offer as a menu
    docs = DocIndex.build(units)
    body = H.answer_body(docs.match_for(0))
    assert body["suggestions"][0] == "Show more" and len(body["pending"]["more"]) >= 1
    assert _quote(body).startswith(f"**{units[0].heading}**\n\nOur terms of sale.")


# Mistral's reply, checked

def test_pick_reply_is_checked():
    m = SimpleNamespace(pieces=split_pieces(["Intro:", "- a\n- b\n- c"]))
    ms = [m, m]
    assert pick.parse('{"passage": 2, "from": 2, "to": 3}', ms) == pick.Pick("lines", 1, 1, 2)
    assert pick.parse('```json\n{"passage": "1", "from": "1", "to": "4"}\n```', ms) == pick.Pick("lines", 0, 0, 3)
    assert pick.parse('{"passage": 0}', ms) == pick.Pick("none")
    assert pick.parse('{"document": 2}', ms) == pick.Pick("document", 1)
    assert pick.parse('{"passage": 1, "from": 3, "to": 2}', ms) == pick.Pick("lines", 0)   # lines: the scores'
    assert pick.parse('{"passage": 1, "from": 1, "to": 9}', ms) == pick.Pick("lines", 0)
    for bad in ('{"passage": 3}', '{"passage": true}', '{"passage": "two"}', '{"document": 5}', "[1]"):
        assert pick.parse(bad, ms) is None, bad


SHOPIFY_REFUND = ("returns", "shopify_refund", "Refund policy", "https://shop.test/policies/refund-policy")


def test_return_contact_line_is_found_and_quoted_alone():
    """Shopify refund policy (15 Dec 2026): no headings, the opening paragraphs
    joined by line breaks, bold labels ending in "."; the contact line was the
    end of a 750-char piece that Mistral only saw the first 300 chars of."""
    docs = DocIndex.build(store_units([_page(*SHOPIFY_REFUND)]))
    m = docs.match_for(0)
    k = _line(m, "any return question")
    assert len(m.pieces[k].text) < 200                                 # its own piece now
    q = _quote(H.answer_body(m.with_run(k, k)))
    assert q.endswith("… You can always contact us for any return question at returns@tilehouse.test.")
    assert "30-day return policy" not in q and "return label" not in q
    assert "[" + str(k + 1) + "] You can always contact us" in pick._passage(1, m)   # Mistral sees it, whole


def test_pick_prompt_shows_lines_whole(monkeypatch):
    long_line = "Clause. " + "word " * 85                              # ~430 chars, one sentence group
    m = SimpleNamespace(unit=SimpleNamespace(doc_title="Terms", heading="Terms"),
                        pieces=split_pieces(["Intro line.\n" + long_line.strip() + " The contact is a@b.test."]))
    prompt = pick._passage(1, m)
    assert "The contact is a@b.test." in prompt and "…" not in prompt


def test_pick_prompt(monkeypatch):
    import app_config
    import llm_fallback
    sent = {}

    class FakeLLM:
        def chat_completion(self, system, user):
            sent["user"] = user
            return {"content": '{"passage": 1, "from": 2, "to": 2}'}
    monkeypatch.setattr(llm_fallback, "LLMClient", FakeLLM)
    monkeypatch.setattr(app_config, "LLM_FALLBACK_ENABLED", True)
    rows = [_page(*SHOPIFY_PRIVACY)]
    docs = DocIndex.build(store_units(rows))
    ms = [docs.match_for(1), docs.match_for(2)]
    assert _REAL_PICK("mail me at a@b.com — financial info?", ms) == pick.Pick("lines", 0, 1, 1)
    assert "a@b.com" not in sent["user"]
    assert "Passage 1: Privacy policy — Personal Information We Collect or Process" in sent["user"]
    assert "[3] - Financial information" in sent["user"] and "Passage 2:" in sent["user"]
    monkeypatch.setattr(app_config, "LLM_FALLBACK_ENABLED", False)
    assert _REAL_PICK("x", ms) is None


def _fake_llm(monkeypatch, reply, output_tokens=500):
    import app_config
    import llm_fallback
    seen = {}

    class FakeLLM:
        def chat_completion(self, system, user):
            seen["max_tokens"] = getattr(self, "max_tokens", None)
            return {"content": reply, "output_tokens": output_tokens}
    monkeypatch.setattr(llm_fallback, "LLMClient", FakeLLM)
    monkeypatch.setattr(app_config, "LLM_FALLBACK_ENABLED", True)
    return seen


def test_pick_has_its_own_token_budget(monkeypatch):
    """The model thinks before answering; at the chat's 500-token default a
    long prompt left an empty answer (server log, 15 Dec: bug 3)."""
    seen = _fake_llm(monkeypatch, '{"passage": 1, "from": 1, "to": 1}')
    docs = DocIndex.build(store_units([_page(*SHOPIFY_PRIVACY)]))
    assert _REAL_PICK("what types", [docs.match_for(1)]) == pick.Pick("lines", 0, 0, 0)
    assert seen["max_tokens"] == pick._MAX_TOKENS >= 1500


@pytest.mark.parametrize("reply", ["", "I think passage 1 answers it.", '{"passage": 7}'])
def test_unusable_reply_falls_back_and_says_why(monkeypatch, caplog, reply):
    _fake_llm(monkeypatch, reply)
    docs = DocIndex.build(store_units([_page(*SHOPIFY_PRIVACY)]))
    chat_log = logging.getLogger("miraq_chat")
    chat_log.addHandler(caplog.handler)
    try:
        with caplog.at_level("WARNING", logger="miraq_chat"):
            assert _REAL_PICK("what types", [docs.match_for(1)]) is None
    finally:
        chat_log.removeHandler(caplog.handler)
    line = next(r.getMessage() for r in caplog.records if "passage pick unusable reply" in r.getMessage())
    assert f"{len(reply)} chars, 500 output tokens" in line and repr(reply[:120]) in line


def test_lines_out_of_range_fall_back_to_the_scores_run(app, privacy_tenant):
    def bad_lines(message, matches):
        return pick.Pick("lines", 0)
    data = _ask(app, privacy_tenant, "can you show me contact details", bad_lines)
    assert data["intent"] == "document_question" and _quote(data)


def test_none_answers_offers_a_person(app, privacy_tenant):
    from handlers.handoff_handler import is_human_handoff_request
    data = _ask(app, privacy_tenant, "can you show me contact details", lambda m, ms: pick.Pick("none"))
    assert data["intent"] == "document_question" and data["products"] == []
    assert "couldn't find" in data["bot_message"] and "verbatim" not in data["metadata"]
    assert data["metadata"]["document"]["not_found"] is True
    assert len(data["metadata"]["document"]["passages"]) == 3
    assert data["suggestions"][0] == "Talk to a person" and is_human_handoff_request(data["suggestions"][0])


def test_none_answers_when_both_fit_goes_to_shopping(app, tenant):
    conv = _conv()
    assert _ask(app, tenant, "what is the warranty on porcelain tiles", lambda m, ms: pick.Pick("none"),
                entities=SimpleNamespace(target_category_slugs=["porcelain"]), conv=conv) is None
    assert choice.STASH_KEY not in conv.context_data


def test_both_stashes_the_picked_lines(app, tenant):
    conv = _conv()
    picked = {}

    def second(message, matches):
        picked["key"] = matches[1].unit.key
        return pick.Pick("lines", 1)
    data = _ask(app, tenant, "what is the warranty on porcelain tiles", second,
                entities=SimpleNamespace(target_category_slugs=["porcelain"]), conv=conv)
    assert data["flow_state"] == H.FLOW_STATE_CHOICE
    assert conv.context_data[choice.STASH_KEY]["answer"]["metadata"]["document"]["passage"] == picked["key"]


def test_pick_is_remembered_and_failure_keeps_the_best(app, privacy_tenant):
    calls = []

    def fake(message, matches):
        calls.append(message)
        return None if "fail" in message else pick.Pick("lines", 0)
    first = _ask(app, privacy_tenant, "can you show me contact details", fake)
    again = _ask(app, privacy_tenant, "Can you show me  CONTACT details", fake)
    assert first["metadata"]["document"]["passage"] == again["metadata"]["document"]["passage"]
    assert calls == ["can you show me contact details"]               # one LLM call, any case or spacing
    q = "contact details please fail"
    assert _ask(app, privacy_tenant, q, fake)["intent"] == "document_question"
    _ask(app, privacy_tenant, q, fake)
    assert calls.count(q) == 2                                        # a failure is never remembered


# A passage that points elsewhere in its document (17 Dec 2026, bug 37): the
# Shopify privacy policy's Complaints section says "contact us using the
# contact details provided below"; its Contact section, which holds the email,
# never ranked in the top 3 for complaint or contact questions.

COMPLAINT_Q = "if I have a complaint about how you process my personal information what should I do"
REFERRED = "says this is given elsewhere"


def _referring(first_reply, contact_reply=None, calls=None):
    """Stand-in for Mistral: the first pick (the shopper's question) gets
    first_reply(matches); the pick for the part pointed to gets contact_reply
    (default: the Contact section's email line)."""
    def fake(message, matches):
        if calls is not None:
            calls.append((message, [m.unit.key for m in matches]))
        if REFERRED not in message:
            return first_reply(matches)
        if contact_reply is not None:
            return contact_reply(matches)
        for i, m in enumerate(matches):
            if m.unit.heading == "Contact":
                k = _line(m, "help@tilehouse.test")
                return pick.Pick("lines", i, k, k)
        return pick.Pick("none")
    return fake


def _complaints(**refer):
    def first(matches):
        for i, m in enumerate(matches):
            if m.unit.heading == "Complaints":
                k = _line(m, "contact details provided below")
                return pick.Pick("lines", i, k, k, **refer)
        raise AssertionError(f"Complaints not in {[m.unit.heading for m in matches]}")
    return first


def _complaints_index(matches):
    return next(i for i, m in enumerate(matches) if m.unit.heading == "Complaints")


def test_passage_pointing_below_brings_the_part_it_points_to(app, privacy_tenant):
    calls = []
    first = _complaints(refer_from=0, refer_to="contact details")

    def first_with_index(matches):
        p = first(matches)
        return p._replace(refer_from=p.passage)
    data = _ask(app, privacy_tenant, COMPLAINT_Q, _referring(first_with_index, calls=calls))
    q = _quote(data)
    assert q.startswith("**Complaints**") and "contact details provided below" in q
    assert "\n\n**Contact**\n\n" in q and "help@tilehouse.test" in q
    assert q in data["bot_message"]                                   # one verbatim block, kept from translation
    meta = data["metadata"]["document"]
    assert meta["passage"].startswith("store:privacy:") and meta["referred"]["passage"].startswith("store:privacy:")
    assert meta["referred"]["passage"] != meta["passage"]
    second = calls[1]
    assert REFERRED in second[0] and "contact details" in second[0]
    assert meta["passage"] not in second[1]                           # never the passage that points
    assert all(k.startswith("store:privacy:") for k in second[1])     # the same document only


def test_no_answer_but_a_pointer_quotes_the_part_alone(app, privacy_tenant):
    def first(matches):
        return pick.Pick("none", refer_from=_complaints_index(matches), refer_to="contact details")
    data = _ask(app, privacy_tenant, COMPLAINT_Q, _referring(first))
    q = _quote(data)
    assert data["intent"] == "document_question" and "not_found" not in data["metadata"]["document"]
    assert q.startswith("**Contact**") and "help@tilehouse.test" in q and "Complaints" not in q
    assert "referred" not in data["metadata"]["document"]


def test_part_pointed_to_not_found_changes_nothing(app, privacy_tenant):
    def first(matches):
        p = _complaints()(matches)
        return p._replace(refer_from=p.passage, refer_to="contact details")
    data = _ask(app, privacy_tenant, COMPLAINT_Q, _referring(first, lambda ms: pick.Pick("none")))
    q = _quote(data)
    assert q.startswith("**Complaints**") and "**Contact**" not in q
    assert "referred" not in data["metadata"]["document"]

    def nothing(matches):
        return pick.Pick("none", refer_from=0, refer_to="contact details")
    data = _ask(app, privacy_tenant, "complaint about my personal information, what now",
                _referring(nothing, lambda ms: None))
    assert data["metadata"]["document"]["not_found"] is True          # LLM failed for the part: as before


def test_no_pointer_means_one_pick_only(app, privacy_tenant):
    calls = []
    data = _ask(app, privacy_tenant, COMPLAINT_Q, _referring(_complaints(), calls=calls))
    assert len(calls) == 1 and "**Contact**" not in _quote(data)


def test_part_pointed_to_is_remembered(app, privacy_tenant):
    calls = []

    def first(matches):
        p = _complaints()(matches)
        return p._replace(refer_from=p.passage, refer_to="contact details")
    for _ in range(2):
        data = _ask(app, privacy_tenant, COMPLAINT_Q, _referring(first, calls=calls))
        assert "help@tilehouse.test" in _quote(data)
    assert len(calls) == 2                                            # one call each, the first time only


def test_pick_reply_with_a_pointer_is_checked():
    m = SimpleNamespace(pieces=split_pieces(["Intro:", "- a\n- b\n- c"]))
    ms = [m, m]
    assert pick.parse('{"passage": 2, "from": 1, "to": 1, "refers_to": " contact details. "}', ms) == \
        pick.Pick("lines", 1, 0, 0, refer_from=1, refer_to="contact details")
    assert pick.parse('{"passage": 0, "referred_by": 1, "refers_to": "section 18"}', ms) == \
        pick.Pick("none", refer_from=0, refer_to="section 18")
    assert pick.parse('{"passage": 1, "refers_to": "contact details"}', ms) == \
        pick.Pick("lines", 0, refer_from=0, refer_to="contact details")
    for unusable in ('"refers_to": 5', '"refers_to": ""', '"refers_to": "' + "x" * 81 + '"'):
        assert pick.parse('{"passage": 1, "from": 1, "to": 1, ' + unusable + '}', ms) == pick.Pick("lines", 0, 0, 0)
    for unusable in ('"referred_by": 3, "refers_to": "a b"', '"refers_to": "a b"', '"referred_by": 1'):
        assert pick.parse('{"passage": 0, ' + unusable + '}', ms) == pick.Pick("none")
    assert "refers_to" in pick._SYSTEM and "referred_by" in pick._SYSTEM


def test_shadow_never_calls_the_pick(app, privacy_tenant):
    assert _ask(app, privacy_tenant, "can you show me contact details",
                lambda *a: pytest.fail("pick called in shadow mode"), mode="shadow") is None


# ── our own documents from a folder ──────────────────────────────────────────

_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_STYLES = (f'<?xml version="1.0" encoding="UTF-8"?><w:styles {_NS}>'
           '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>'
           '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>'
           '</w:styles>')


def _docx(path, paras):
    body = "".join(
        (f'<w:p><w:pPr><w:pStyle w:val="{st}"/></w:pPr>' if st else "<w:p>")
        + f'<w:r><w:t xml:space="preserve">{t}</w:t></w:r></w:p>' for t, st in paras)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {_NS}><w:body>{body}</w:body></w:document>')
        z.writestr("word/styles.xml", _STYLES)


def test_miraq_docs_folder(tmp_path, monkeypatch):
    folder, built_dir = tmp_path / "docs", tmp_path / "built"
    folder.mkdir()
    _docx(folder / "terms_of_service.docx", [("MiraQ Terms", "Title"), ("Using the chat", "Heading1"),
                                             ("Be nice.", None)])
    _docx(folder / "data_requests.docx", [("How to ask", "Heading1"), ("Email us.", None)])
    (folder / "~$terms_of_service.docx").write_bytes(b"lock")
    (folder / "docs.json").write_text(json.dumps(
        {"data_requests.docx": {"title": "Data requests", "url": "https://example.com/data/"}}))
    monkeypatch.setattr(config, "MIRAQ_DOCS_DIR", str(folder))
    monkeypatch.setattr(config, "BUILT_DIR", str(built_dir))
    monkeypatch.setattr(miraq_docs, "get_policy", lambda: None)
    miraq_docs.reset_cache()
    docs = {d.key: d for d in miraq_docs.load_miraq_docs()}
    assert set(docs) == {"terms_of_service", "data_requests"}
    assert docs["terms_of_service"].title == "MiraQ Terms"
    assert docs["data_requests"].title == "Data requests" and docs["data_requests"].doc.url == "https://example.com/data/"
    assert (built_dir / "terms_of_service.json").exists()
    # never rebuilt: edits to the built copy stay until it is deleted
    p = built_dir / "data_requests.json"
    j = json.loads(p.read_text())
    j["sections"][0]["paragraphs"] = ["Edited by hand."]
    p.write_text(json.dumps(j))
    _docx(folder / "data_requests.docx", [("How to ask", "Heading1"), ("Changed source.", None)])
    miraq_docs.reset_cache()
    d = {x.key: x for x in miraq_docs.load_miraq_docs()}["data_requests"]
    assert d.doc.sections[0].paragraphs == ["Edited by hand."]
    u = miraq_units([d])[0]
    assert u.link == "https://example.com/data/#:~:text=How%20to%20ask"
    miraq_docs.reset_cache()


def test_miraq_docs_without_url_quote_without_link(tmp_path, monkeypatch):
    folder = tmp_path / "docs"
    folder.mkdir()
    _docx(folder / "notes.docx", [("Intro text.", None)])
    monkeypatch.setattr(config, "MIRAQ_DOCS_DIR", str(folder))
    monkeypatch.setattr(config, "BUILT_DIR", str(tmp_path / "built"))
    monkeypatch.setattr(miraq_docs, "get_policy", lambda: None)
    miraq_docs.reset_cache()
    (d,) = miraq_docs.load_miraq_docs()
    (u,) = miraq_units([d])
    assert u.link is None and u.doc_title == "Notes"
    pieces = split_pieces(u.paragraphs)
    match = SimpleNamespace(unit=u, pieces=pieces, span=(0, len(pieces) - 1, ()), d=0.9)
    body = H.answer_body(match)
    assert "Read more" not in body["bot_message"] and "button" not in body["metadata"]["document"]
    miraq_docs.reset_cache()


# ── embedding client fails safe ──────────────────────────────────────────────

def test_embed_client_backs_off(monkeypatch):
    import importlib
    real = importlib.reload(embed_client)          # undo the stand-in for this test
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise ConnectionError("refused")
    monkeypatch.setattr(real.requests, "post", boom)
    real.reset_for_tests()
    assert real.embed(["a"]) is None and calls["n"] == 1
    assert real.embed(["a"]) is None and calls["n"] == 1          # backing off, no new call
    real.reset_for_tests()
    sent = {}

    class Ok:
        def raise_for_status(self):
            pass

        def json(self):
            return {"model": "m", "vectors": [[1.0, 0.0]]}

    def capture(url, json, timeout):
        sent.update(json)
        return Ok()
    monkeypatch.setattr(real.requests, "post", capture)
    real.embed_query("is my data safe")
    assert sent["kind"] == "query"                                 # shopper messages get the model's prefix
    real.embed(["Data retention"], bulk=True)
    assert sent["kind"] == "passage"
    assert real.embed_query("") is None
    real.reset_for_tests()


# ── translation keeps the quote; channels get a button ───────────────────────

class _FakeProvider:
    name = "fake-test"

    def translate_batch(self, texts, source, target):
        return [f"[MR] {t}" for t in texts]


def _answer(built, q="what is the warranty"):
    docs, _, _ = built
    return H.answer_body(docs.best(q, fake_embed([q])[0]))


def test_translation_leaves_quote_alone(built):
    from translation.turn import _translate_around_verbatim
    body = _answer(built)
    out = _translate_around_verbatim(_FakeProvider(), body["bot_message"], body["metadata"]["verbatim"], "mr")
    assert body["metadata"]["verbatim"] in out and out.startswith("[MR] Here's the answer")


def test_channel_turn_has_read_more_button(built):
    from channels import common
    body = _answer(built)
    data = {"intent": "document_question", "bot_message": body["bot_message"],
            "metadata": body["metadata"], "suggestions": body["suggestions"]}
    try:
        turn = common.build_turn(data, max_products=3)
    except Exception as e:  # get_currency_symbol needs a store; stub it
        pytest.skip(f"build_turn needs store context here: {e}")
    btn = body["metadata"]["document"]["button"]
    assert [l.url for l in turn.links] == [btn["url"]]
    assert "Read more:" not in turn.text and body["metadata"]["verbatim"].split("\n")[-1][:30] in turn.text


# ── MiraQ's own documents answer only when the shopper asks about MiraQ ─────

def _passage(data):
    return (data or {}).get("metadata", {}).get("document", {}).get("passage", "")


def test_privacy_question_without_miraq_never_quotes_miraq(app, tenant, with_miraq):
    loader = FakeLoader()
    _ready(tenant, loader)
    data = _call(app, tenant, loader, "how long do you keep chat history")
    assert not _passage(data).startswith("miraq:")             # the store's documents, or nothing


@pytest.fixture()
def with_miraq(monkeypatch, policy_doc):
    """The tenant fixture leaves our own documents out; these tests need them."""
    md = miraq_docs.MiraqDoc(key="privacy_policy", title="MiraQ privacy policy", doc=policy_doc)
    monkeypatch.setattr(miraq_docs, "load_miraq_docs", lambda: [md])
    monkeypatch.setattr(context, "load_miraq_docs", lambda: [md])    # context imported it by name


def _miraq_hidden(ctx, message):
    from doc_routing.route import _hidden_for
    hidden = _hidden_for(ctx, message)
    miraq = {i for i, u in enumerate(ctx.docs.units) if u.source == "miraq"}
    store = {i for i, u in enumerate(ctx.docs.units) if u.source == "store"}
    assert miraq and store and not (hidden & store)            # store passages are never hidden here
    return miraq <= hidden, not (miraq & hidden)


@pytest.mark.parametrize("q", ["how long does MiraQ keep chat history",
                               "how long does miraq keep my chat history?",
                               "What is MiraQ's privacy policy"])
def test_naming_miraq_lets_miraqs_policy_answer(tenant, with_miraq, q):
    ctx = _ready(tenant, FakeLoader())
    all_hidden, none_hidden = _miraq_hidden(ctx, q)
    assert none_hidden


@pytest.mark.parametrize("q", ["how long do you keep chat history", "what is your privacy policy",
                               "do you share my address with anyone"])
def test_other_questions_hide_miraqs_policy(tenant, with_miraq, q):
    ctx = _ready(tenant, FakeLoader())
    all_hidden, none_hidden = _miraq_hidden(ctx, q)
    assert all_hidden


def test_names_come_from_docs_json(tenant, with_miraq, monkeypatch):
    monkeypatch.setattr(miraq_docs, "names_by_key", lambda: {"privacy_policy": ("this chat",)})
    ctx = _ready(tenant, FakeLoader())
    assert _miraq_hidden(ctx, "how long does this chat keep history")[1]
    assert _miraq_hidden(ctx, "how long does MiraQ keep chat history")[0]


def test_deleted_documents_stay_hidden_too(tenant, with_miraq):
    from doc_routing.route import _hidden_for
    ctx = _ready(tenant, FakeLoader())
    store_i = next(i for i, u in enumerate(ctx.docs.units) if u.source == "store")
    view = replace(ctx, hidden_units=frozenset({store_i}))
    assert store_i in _hidden_for(view, "what does MiraQ store")


def test_docs_json_asked_as_is_read(tmp_path, monkeypatch):
    import json as _json
    meta = {"privacy_policy.docx": {"asked_as": ["MiraQ", " this chat ", ""]}}
    built = tmp_path / "built"
    built.mkdir()
    payload = {"title": "Privacy", "url": "", "sections": [
        {"id": "intro", "number": "", "title": "Privacy", "heading": "", "paragraphs": ["We keep chats 30 days."]}]}
    (built / "privacy_policy.json").write_text(_json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(config, "BUILT_DIR", str(built))
    doc = miraq_docs._load_one(str(tmp_path / "privacy_policy.docx"), meta)
    assert doc.asked_as == ("MiraQ", "this chat")
    assert miraq_docs._load_one(str(tmp_path / "privacy_policy.docx"), {}).asked_as == ("MiraQ",)


@pytest.mark.parametrize("message,expected", [
    ("What is MiraQ's privacy policy?", True), ("miraq privacy", True), ("MIRAQ", True),
    ("miraqx privacy", False), ("privacy policy", False), ("", False),
])
def test_asks_about_whole_words(message, expected):
    from doc_routing.miraq_docs import asks_about
    assert asks_about(message, ("MiraQ",)) is expected
