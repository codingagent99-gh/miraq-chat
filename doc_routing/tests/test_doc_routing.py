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
from doc_routing import choice, config, context, miraq_docs, route, tiebreak
from doc_routing.index import CatalogIndex, DocIndex, catalog_phrases
from doc_routing.units import miraq_units, store_units
from handlers import document_handler as H
from policy_search import document
from policy_search import source as src_mod
from policy_search.match import tokens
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
    pos = [m.unit.paragraphs.index(p) for p in m.paragraphs]
    assert pos == list(range(pos[0], pos[0] + len(pos)))          # one continuous, word-for-word run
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


def test_first_message_stands_aside_until_index_is_ready(app, tenant):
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
    match = SimpleNamespace(unit=u, paragraphs=u.paragraphs, d=0.9)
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
