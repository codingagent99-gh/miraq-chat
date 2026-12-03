#!/usr/bin/env python3
"""
doc_routing/eval_routing.py - how well does document routing work with REAL
embedding models? Compares models and scoring options side by side.

Run on the server from the project folder (the embedding service is NOT used:
each model is loaded inside this script, so the live service is untouched;
a model not downloaded yet is downloaded into embed_service/models once):

    python -m doc_routing.eval_routing
    python -m doc_routing.eval_routing --snapshot .tenant_snapshots/<tenant_id>/catalog.json
    python -m doc_routing.eval_routing --models BAAI/bge-small-en-v1.5
    python -m doc_routing.eval_routing --detail 3       # mistakes of the 3 best setups

Documents: our real privacy policy (eval_fixtures/real_privacy_policy.json, or
--policy sample) and a store's returns / shipping / FAQ pages (eval_fixtures/).
Catalog: a small tile catalog, or a store's real one with --snapshot (much
closer to real life: product names full of "tiles" pull shopping similarity up).

Runs the same code chat uses (indexes, calibration, decision rule). It does
not run the shopping classifier, so "both" (ask the shopper) never appears;
those count as "document". "neither" and "products" both leave a message to
the shopping flow, so either is right for a non-document message.

Nothing is written anywhere except the model download.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_fixtures")

DEFAULT_MODELS = "BAAI/bge-small-en-v1.5,BAAI/bge-base-en-v1.5"
_BGE_EN_PREFIX = "Represent this sentence for searching relevant passages: "

# ── labelled questions ───────────────────────────────────────────────────────

PRIVACY = {   # question -> acceptable section ids (None = any privacy passage)
    "What data do you collect?": ("2-information-you-provide", "2-information-collected-automatically", "2"),
    "Is my chat sent to AI?": ("3-ai-providers-and-model-training",),
    "Is my chat sent to an AI company?": ("3-ai-providers-and-model-training",),
    "Do you use my chats to train AI?": ("3-ai-providers-and-model-training",),
    "which AI do you use": ("3-ai-providers-and-model-training",),
    "does mistral see my name": ("3-ai-providers-and-model-training",),
    "How long do you keep my chats?": ("7",),
    "How do I delete my data?": ("7", "9"),
    "delete my chat history": ("7", "9"),
    "Do you store my email or card details?": ("2-information-you-provide",),
    "do you sell my data": ("3", "5"),
    "do you share my data with third parties": ("5",),
    "who do you share my information with": ("5",),
    "do you use cookies": ("4",),
    "do you track me": ("4", "15"),
    "do you store anything in my browser": ("4",),
    "where is my data stored?": ("6",),
    "is my data stored in India": ("6",),
    "is my data safe": ("8",),
    "are my messages encrypted": ("8",),
    "what are my privacy rights": ("9",),
    "can I get a copy of my data": ("9",),
    "GDPR request": ("9",),
    "how do I make a privacy complaint": ("10",),
    "who can I contact about privacy?": ("18", "10"),
    "do you share data with the police": ("11",),
    "is it safe for children": ("12",),
    "do you record my conversations": ("2-information-collected-automatically",),
    "does the bot make automated decisions about me": ("14",),
    "do you honour do not track": ("15",),
    "has the privacy policy changed": ("16",),
    "who is responsible for my data": ("17", "1-two-categories-of-data-and-our-different-roles"),
    "do you keep logs of my ip address": None,
    "who can see my chats": None,
}

STORE = {     # question -> acceptable headings (None = any passage from the store's pages)
    "what is your return policy?": None,
    "can I return tiles I don't need?": None,
    "how many days do I have to return?": ("Return window",),
    "my tiles arrived damaged": ("Damaged or wrong items",),
    "how long does a refund take?": ("Refunds",),
    "do you accept exchanges": ("Exchanges",),
    "what are the delivery charges": ("Delivery charges",),
    "do you deliver to Goa?": ("Delivery areas",),
    "how long does delivery take?": ("Delivery time",),
    "cash on delivery available?": ("Cash on delivery",),
    "can I pick up from the store": None,
    "do you have a showroom?": ("Do you have a showroom?",),
    "can I pay in EMI instalments": ("Can I pay in instalments?",),
    "how should I clean matte tiles": ("How do I clean matte tiles?",),
    "what warranty do you give": ("What is the warranty?",),
    "are the tiles frost resistant": ("Are your tiles frost resistant?",),
}

PRODUCTS = [
    "show me matte tiles", "do you have blue tiles", "show me privacy screen tiles",
    "do you have privacy glass", "porcelain floor tiles 600x600", "white glossy wall tiles",
    "anti skid bathroom tiles", "wood look planks", "mosaic tiles for kitchen backsplash",
    "grey outdoor tiles", "ansel matte floor tile", "carrara marble look tiles",
    "tiles under 50 per sq ft", "something for my living room floor", "black kitchen tiles",
    "subway tiles", "hexagon tiles for bathroom", "large format tiles", "terrazzo",
    "tiles for swimming pool",
]

NEITHER = ["hi", "hello there", "thanks!", "ok", "who won the match", "what's the weather",
           "asdfgh", "tell me a joke", "good morning", "are you a bot"]


# ── documents and catalog ────────────────────────────────────────────────────

def _units(policy: str):
    from doc_routing.miraq_docs import MiraqDoc
    from doc_routing.units import miraq_units, store_units
    from policy_search import document, source
    from store_docs.parse import parse_page

    if policy == "real":
        with open(os.path.join(FIX, "real_privacy_policy.json"), encoding="utf-8") as f:
            pdoc = document.parse_policy(json.load(f))
    else:
        with open(os.path.join(FIX, "sample_policy.html"), encoding="utf-8") as f:
            blocks, full = source.blocks_from_html(f.read())
        pdoc = document.parse_policy(source.build_policy(blocks, full, "https://example.com/privacy/"))

    def page(kind, name, title):
        with open(os.path.join(FIX, name + ".html"), encoding="utf-8") as f:
            return {"kind": kind, "title": title, "url": f"https://shop.test/{kind}/",
                    **parse_page(f.read(), title)}
    rows = [page("returns", "returns", "Refund and Returns Policy"),
            page("shipping", "shipping", "Shipping"), page("faq", "faq_mixed", "FAQ")]
    return (miraq_units([MiraqDoc(key="privacy_policy", title="MiraQ privacy policy", doc=pdoc)])
            + store_units(rows))


def _toy_catalog():
    from types import SimpleNamespace as NS
    terms = ("Matte", "Glossy", "Satin", "Blue", "White", "Grey", "Beige", "Black", "600x600",
             "300x600", "Porcelain", "Ceramic", "Vitrified")
    names = [f"{a} {b}" for a in ("Ansel", "Carrara", "Oslo", "Terra", "Nova", "Slate")
             for b in ("Matte Floor Tile", "Glossy Wall Tile", "Porcelain Plank", "Mosaic Sheet")]
    return NS(
        categories=[{"name": c} for c in ("Floor Tiles", "Wall Tiles", "Bathroom Tiles", "Kitchen Tiles",
                                          "Outdoor Tiles", "Mosaic Tiles", "Marble Look", "Wood Look Planks")],
        tags=[{"name": "Anti-skid"}, {"name": "New arrival"}],
        attribute_by_key={"pa_finish": NS(terms=[NS(name=t) for t in terms])},
        products_newest_first=list(enumerate({"name": n} for n in names)),
    )


def _snapshot_catalog(path: str):
    """A store's real catalog from its snapshot (.tenant_snapshots/<tenant_id>/catalog.json)."""
    from types import SimpleNamespace as NS
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    attrs = {}
    for i, a in enumerate(data.get("all_attributes_raw") or []):
        attrs[i] = NS(terms=[NS(name=t.get("name", "")) for t in (a.get("terms") or []) if isinstance(t, dict)])
    products = [p for p in (data.get("products") or []) if isinstance(p, dict)]
    products.sort(key=lambda p: str(p.get("date_created") or p.get("created_at") or ""), reverse=True)
    return NS(categories=data.get("categories") or [], tags=data.get("tags") or [],
              attribute_by_key=attrs, products_newest_first=list(enumerate(products)))


# ── a model, loaded here ─────────────────────────────────────────────────────

def _load_model(name: str):
    import numpy as np
    from fastembed import TextEmbedding
    prefix = _BGE_EN_PREFIX if name.startswith("BAAI/bge-") and name.endswith("-en-v1.5") else ""
    cache = os.getenv("EMBED_CACHE_DIR", os.path.join(ROOT, "embed_service", "models"))
    t = time.time()
    model = TextEmbedding(name, cache_dir=cache, threads=int(os.getenv("EMBED_THREADS", "2")))

    def embed(texts, bulk=False, query=False):
        if not texts:
            return None
        texts = [(prefix + x if query else x)[:2000] for x in texts]
        v = np.asarray(list(model.embed(texts)), dtype="float32")
        n = np.linalg.norm(v, axis=1, keepdims=True)
        n[n == 0] = 1.0
        return v / n
    print(f"  loaded {name} in {time.time() - t:.1f}s (query prefix: {'yes' if prefix else 'no'})")
    return embed


# ── run ──────────────────────────────────────────────────────────────────────

VARIANTS = [  # (label, use_titles, bm25_weight)
    ("titles+bm25 .15 (now)", True, 0.15),
    ("titles+bm25 .30", True, 0.30),
    ("paras+bm25 .15", False, 0.15),
    ("paras+bm25 .30", False, 0.30),
]
GATES = ("floor", "peak")


def _cases():
    return ([(q, "document", ("miraq", exp)) for q, exp in PRIVACY.items()]
            + [(q, "document", ("store", exp)) for q, exp in STORE.items()]
            + [(q, "products", None) for q in PRODUCTS] + [(q, "neither", None) for q in NEITHER])


def _passage_ok(m, where):
    src, exp = where
    if m.unit.source != src:
        return False
    if exp is None:
        return True
    return any(m.unit.key.endswith(f":{e}") or m.unit.heading == e for e in exp)


def run_model(name, units, loader, detail_store):
    import numpy as np
    from doc_routing.calibrate import calibrate
    from doc_routing.index import CatalogIndex, DocIndex
    from doc_routing.route import decide
    from utils import embed_client

    embed = _load_model(name)
    embed_client.embed = embed
    docs, catalog = DocIndex.build(units), CatalogIndex.build(loader)
    cal = calibrate(docs, catalog)
    no_floor = dataclasses.replace(cal, floor=-2.0)
    print(f"  passages={len(units)} catalog={len(catalog.phrases)} | threshold={cal.threshold:.3f} "
          f"band=±{cal.band:.3f} floor={cal.floor:.3f} (unrelated median {cal.unrelated_median:.3f}; "
          f"own examples separate {cal.accuracy:.0%})")

    cases = _cases()
    qv = embed([q for q, _, _ in cases], query=True)
    # "about nothing" for the peak gate, learned from this catalog: how much a
    # catalog entry's best passage stands out from the rest (catalog entries
    # are not document questions, so that is what noise looks like)
    k = min(300, len(catalog.phrases))
    pick = np.linspace(0, len(catalog.phrases) - 1, k).astype(int)
    noise_texts = [catalog.phrases[int(i)] for i in pick]
    nv = embed(noise_texts, query=True)

    rows = []
    for label, use_titles, bw in VARIANTS:
        noise_peaks = [docs.best(t, v, use_titles=use_titles, bm25_weight=bw).peak for t, v in zip(noise_texts, nv)]
        peak_floor = float(np.percentile(noise_peaks, 90))
        for gate in GATES:
            stats = {"doc_route": 0, "doc_full": 0, "prod": 0, "neither": 0, "unsure": 0}
            mistakes = []
            for (q, want, where), v in zip(cases, qv):
                m = docs.best(q, v, use_titles=use_titles, bm25_weight=bw)
                s, _ = catalog.best(v)
                d = m.d if m else 0.0
                if gate == "floor":
                    got = decide(d, s, cal, catalog_hits=False)
                else:
                    got = "neither" if (m is None or m.peak < peak_floor) else decide(d, s, no_floor, False)
                if got == "unsure":
                    stats["unsure"] += 1
                base = "document" if got == "both" else got
                note = ""
                if want == "document":
                    if base == "document":
                        stats["doc_route"] += 1
                        if _passage_ok(m, where):
                            stats["doc_full"] += 1
                        else:
                            note = f"wrong passage -> {m.unit.key}"
                    elif got != "unsure":
                        note = f"missed -> {got}"
                elif base in ("neither", "products"):
                    stats["prod" if want == "products" else "neither"] += 1
                elif got != "unsure":
                    note = f"answered from {m.unit.key}"
                if note or got == "unsure":
                    mistakes.append(f"    {note or 'unsure (Mistral)':<58} d={d:.3f} s={s:.3f} "
                                    f"peak={m.peak if m else 0:.3f} | {want}: {q!r}")
            rows.append((name, label, gate, stats, peak_floor))
            detail_store.append((stats, name, label, gate, peak_floor, mistakes))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare models and scoring options for document routing.")
    ap.add_argument("--models", default=DEFAULT_MODELS, help=f"comma-separated (default {DEFAULT_MODELS})")
    ap.add_argument("--snapshot", help="a store's catalog.json (.tenant_snapshots/<tenant_id>/catalog.json)")
    ap.add_argument("--policy", choices=("real", "sample"), default="real")
    ap.add_argument("--detail", type=int, default=2, help="print the mistakes of the N best setups (default 2)")
    args = ap.parse_args()

    units = _units(args.policy)
    loader = _snapshot_catalog(args.snapshot) if args.snapshot else _toy_catalog()
    n_doc = len(PRIVACY) + len(STORE)
    print(f"questions: {n_doc} document, {len(PRODUCTS)} shopping, {len(NEITHER)} off-topic | "
          f"policy={args.policy} catalog={'snapshot' if args.snapshot else 'toy'}\n")

    all_rows, details = [], []
    for name in [m.strip() for m in args.models.split(",") if m.strip()]:
        print(name)
        try:
            all_rows += run_model(name, units, loader, details)
        except Exception as e:
            print(f"  skipped: {type(e).__name__}: {e}")
        print()

    print(f"{'model':<26} {'passage scoring':<22} {'gate':<6} {'doc right':>10} {'doc routed':>11} "
          f"{'shopping ok':>12} {'off-topic ok':>13} {'unsure':>7}")
    for name, label, gate, st, _ in all_rows:
        print(f"{name.split('/')[-1]:<26} {label:<22} {gate:<6} {st['doc_full']:>5}/{n_doc:<4} "
              f"{st['doc_route']:>6}/{n_doc:<4} {st['prod']:>7}/{len(PRODUCTS):<4} "
              f"{st['neither']:>8}/{len(NEITHER):<4} {st['unsure']:>7}")
    print("\ndoc right = right route AND right passage. unsure = would go to Mistral.")

    details.sort(key=lambda x: -(x[0]["doc_full"] + x[0]["prod"] + x[0]["neither"]))
    for stats, name, label, gate, peak_floor, mistakes in details[:args.detail]:
        print(f"\n── mistakes / unsure: {name} | {label} | {gate}"
              + (f" (peak floor {peak_floor:.3f})" if gate == "peak" else ""))
        print("\n".join(mistakes) if mistakes else "    none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
