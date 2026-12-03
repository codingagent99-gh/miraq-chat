#!/usr/bin/env python3
"""
doc_routing/eval_routing.py - how well does the REAL embedding model route?

Run on the server, with the embedding service up, from the project folder:

    python -m doc_routing.eval_routing              # summary + every mistake
    python -m doc_routing.eval_routing --all        # every question
    python -m doc_routing.eval_routing --llm        # let Mistral decide the unsure ones

Uses the sample documents in doc_routing/eval_fixtures/ (a sample privacy
policy, a store's returns / shipping / FAQ pages), a tile catalog and
labelled questions, and runs exactly the code
chat uses: indexes, the store's learned calibration, the decision rule. It
does not run the shopping classifier, so "both" (ask the shopper) never
appears here; those messages count as "document".

Nothing is written anywhere.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter

os.environ.setdefault("ECOMMERCE_BACKEND", "woocommerce")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_fixtures")

# ── labelled questions ───────────────────────────────────────────────────────

PRIVACY = {   # question -> expected section id in the sample policy (None = any privacy passage)
    "What data do you collect?": "2-information-you-provide",
    "Is my chat sent to an AI company?": "3-ai-providers-and-model-training",
    "Do you use my chats to train AI?": "3-ai-providers-and-model-training",
    "which AI do you use": "3-ai-providers-and-model-training",
    "How long do you keep my chats?": "7",
    "How do I delete my data?": "7",
    "Who can I contact about privacy?": "18",
    "do you sell my data": "3",
    "do you share my data with third parties": "5",
    "do you use cookies": "4",
    "do you store anything in my browser": "4",
    "where is my data stored?": "6",
    "is my data safe": "8",
    "are my messages encrypted": "8",
    "what are my privacy rights": "9",
    "can I get a copy of my data": "9",
    "how do I make a privacy complaint": "10",
    "do you share data with the police": "11",
    "is it safe for children": "12",
    "does the bot make automated decisions about me": "14",
    "has the privacy policy changed": "16",
    "do you keep logs of my ip address": None,
    "does mistral see my name": None,
    "who can see my chats": None,
}

STORE = {     # question -> expected heading (None = any passage from that store's pages)
    "what is your return policy?": None,
    "can I return tiles I don't need?": None,
    "how many days do I have to return?": "Return window",
    "my tiles arrived damaged": "Damaged or wrong items",
    "how long does a refund take?": "Refunds",
    "do you accept exchanges": "Exchanges",
    "what are the delivery charges": "Delivery charges",
    "do you deliver to Goa?": "Delivery areas",
    "how long does delivery take?": "Delivery time",
    "cash on delivery available?": "Cash on delivery",
    "can I pick up from the store": None,
    "do you have a showroom?": "Do you have a showroom?",
    "can I pay in EMI instalments": "Can I pay in instalments?",
    "how should I clean matte tiles": "How do I clean matte tiles?",
    "what warranty do you give": "What is the warranty?",
    "are the tiles frost resistant": "Are your tiles frost resistant?",
}

PRODUCTS = [
    "show me matte tiles", "do you have blue tiles", "show me privacy screen tiles",
    "do you have privacy glass", "porcelain floor tiles 600x600", "white glossy wall tiles",
    "anti skid bathroom tiles", "wood look planks", "mosaic tiles for kitchen backsplash",
    "grey outdoor tiles", "ansel matte floor tile", "carrara marble look tiles",
    "tiles under 50 per sq ft", "something for my living room floor", "black kitchen tiles",
]

NEITHER = ["hi", "thanks!", "who won the match", "what's the weather", "asdfgh", "tell me a joke"]


# ── fixtures ─────────────────────────────────────────────────────────────────

def _units():
    from doc_routing.miraq_docs import MiraqDoc
    from doc_routing.units import miraq_units, store_units
    from policy_search import document, source
    from store_docs.parse import parse_page

    with open(os.path.join(FIX, "sample_policy.html"), encoding="utf-8") as f:
        blocks, full = source.blocks_from_html(f.read())
    policy = document.parse_policy(source.build_policy(blocks, full, "https://example.com/privacy/"))
    def page(kind, name, title):
        with open(os.path.join(FIX, name + ".html"), encoding="utf-8") as f:
            return {"kind": kind, "title": title, "url": f"https://shop.test/{kind}/",
                    **parse_page(f.read(), title)}
    rows = [page("returns", "returns", "Refund and Returns Policy"),
            page("shipping", "shipping", "Shipping"), page("faq", "faq_mixed", "FAQ")]
    return (miraq_units([MiraqDoc(key="privacy_policy", title="MiraQ privacy policy", doc=policy)])
            + store_units(rows))


class _Catalog:
    categories = [{"name": c} for c in ("Floor Tiles", "Wall Tiles", "Bathroom Tiles", "Kitchen Tiles",
                                        "Outdoor Tiles", "Mosaic Tiles", "Marble Look", "Wood Look Planks")]
    tags = [{"name": "Anti-skid"}, {"name": "New arrival"}]

    def __init__(self):
        from types import SimpleNamespace as NS
        terms = ("Matte", "Glossy", "Satin", "Blue", "White", "Grey", "Beige", "Black", "600x600",
                 "300x600", "Porcelain", "Ceramic", "Vitrified")
        self.attribute_by_key = {"pa_finish": NS(terms=[NS(name=t) for t in terms])}
        names = [f"{a} {b}" for a in ("Ansel", "Carrara", "Oslo", "Terra", "Nova", "Slate")
                 for b in ("Matte Floor Tile", "Glossy Wall Tile", "Porcelain Plank", "Mosaic Sheet")]
        self.products_newest_first = list(enumerate({"name": n} for n in names))


# ── run ──────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Measure document routing with the real model.")
    ap.add_argument("--all", action="store_true", help="print every question, not only mistakes")
    ap.add_argument("--llm", action="store_true", help="ask Mistral about the unsure ones")
    args = ap.parse_args()

    from doc_routing.calibrate import calibrate
    from doc_routing.index import CatalogIndex, DocIndex
    from doc_routing.route import decide
    from utils import embed_client

    units = _units()
    docs, catalog = DocIndex.build(units), CatalogIndex.build(_Catalog())
    if docs is None or catalog is None:
        print("Embedding service unavailable: start it (pm2 start embed_service.config.js) and retry.")
        return 1
    cal = calibrate(docs, catalog)
    print(f"model={embed_client.model_name()}  passages={len(units)}  catalog={len(catalog.phrases)}")
    print(f"learned: threshold={cal.threshold:.3f} band=±{cal.band:.3f} floor={cal.floor:.3f} "
          f"(unrelated pairs: median {cal.unrelated_median:.3f}; own examples separate {cal.accuracy:.0%})\n")

    cases = ([(q, "document", ("miraq", sec)) for q, sec in PRIVACY.items()]
             + [(q, "document", ("store", h)) for q, h in STORE.items()]
             + [(q, "products", None) for q in PRODUCTS] + [(q, "neither", None) for q in NEITHER])

    tally, wrong_passage, unsure = Counter(), 0, 0
    for q, want, where in cases:
        vec = embed_client.embed_query(q)
        m = docs.best(q, vec)
        s, cat = catalog.best(vec)
        d = m.d if m else 0.0
        got = decide(d, s, cal, catalog_hits=False)
        if got == "unsure":
            unsure += 1
            if args.llm:
                from doc_routing.tiebreak import tiebreak
                got = (tiebreak(q, m.top_titles if m else [], cat) or "products") + "*"
        base = got.rstrip("*").replace("both", "document")
        # "neither" and "products" both leave the message to the shopping flow
        ok = base == want or (want != "document" and base in ("neither", "products"))
        passage_note = ""
        if ok and want == "document" and m is not None:
            src, exp = where
            good = m.unit.source == src and (exp is None or m.unit.key.endswith(f":{exp}") or m.unit.heading == exp)
            if not good:
                wrong_passage += 1
                ok = False
                passage_note = f"  wrong passage (wanted {exp or src})"
        tally[(want, ok)] += 1
        if args.all or not ok or want == "neither":
            mark = "ok " if ok else "BAD"
            print(f"{mark} want={want:<9} got={got:<10} d={d:.3f} s={s:.3f} x={d - s:+.3f} | {q!r}"
                  f" -> {m.unit.key if m else None}{passage_note}")

    print()
    for want in ("document", "products", "neither"):
        good, bad = tally[(want, True)], tally[(want, False)]
        print(f"{want:<9} {good}/{good + bad} right")
    print(f"unsure (would ask Mistral): {unsure}   right route but wrong passage: {wrong_passage}")
    print("\n* = decided by Mistral" if args.llm else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
