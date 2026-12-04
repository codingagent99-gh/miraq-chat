"""
doc_routing/index.py — meaning-based search over a store's document passages
and over its catalog vocabulary.

Both sides are embedded with the same model (embed_service), so their
similarity scores are directly comparable:

  DocIndex       one vector per passage title (section heading / FAQ question)
                 and one per paragraph ("<title>\\n<paragraph>")
  CatalogIndex   one vector per catalog phrase: category, tag and attribute
                 value names, and product names (newest first, capped)

Nothing here knows about topics or keywords: everything indexed comes from
the store's own documents and catalog.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from doc_routing import config
from doc_routing.units import Unit
from policy_search.match import BM25, pick_window
from utils import embed_client


@dataclass(frozen=True)
class DocMatch:
    unit: Unit
    d: float                    # best meaning-based similarity of the question to this passage
    paragraphs: List[str]       # the continuous run to quote
    top_titles: List[str]       # best few passages, for the tie-breaker prompt
    peak: float = 0.0           # how far the best passage stands out: d - median over all passages


class DocIndex:
    def __init__(self, units: List[Unit], vectors, rows: List[Tuple[int, int]]):
        self.units = units
        self.vectors = vectors              # (R, dim), L2-normalised
        self.rows = rows                    # row -> (unit index, paragraph index | -1 for the title)
        self._para_rows = [r for r, (_, p) in enumerate(rows) if p >= 0]
        self._bm25 = BM25([units[u].paragraphs[p] for u, p in (rows[r] for r in self._para_rows)])

    @staticmethod
    def texts_for(units: List[Unit]) -> Tuple[List[str], List[Tuple[int, int]]]:
        texts, rows = [], []
        for ui, u in enumerate(units):
            texts.append(u.title)
            rows.append((ui, -1))
            for pi, p in enumerate(u.paragraphs):
                texts.append(f"{u.title}\n{p}")
                rows.append((ui, pi))
        return texts, rows

    @classmethod
    def build(cls, units: List[Unit]) -> Optional["DocIndex"]:
        """None if there's nothing to index or the embedding service is unavailable."""
        if not units:
            return None
        texts, rows = cls.texts_for(units)
        vecs = embed_client.embed(texts, bulk=True)
        if vecs is None:
            return None
        return cls(units, vecs, rows)

    def title_rows(self) -> List[int]:
        return [r for r, (_, p) in enumerate(self.rows) if p < 0]

    def unit_of_row(self, r: int) -> int:
        return self.rows[r][0]

    def best(self, question: str, q_vec, *, use_titles: bool = True,
             bm25_weight: Optional[float] = None, hidden_units=frozenset()) -> Optional[DocMatch]:
        """use_titles / bm25_weight: only eval_routing.py changes these, to
        compare scoring options; chat uses the defaults.
        hidden_units: passages that must not be matched (a document deleted
        since this index was built — doc_routing/context.py)."""
        import numpy as np
        bw = config.BM25_WEIGHT if bm25_weight is None else bm25_weight
        sims = self.vectors @ q_vec                                    # (R,)
        n_units = len(self.units)
        unit_sim = np.full(n_units, -1.0, dtype="float32")
        for r, (u, p) in enumerate(self.rows):
            if (use_titles or p >= 0) and sims[r] > unit_sim[u]:
                unit_sim[u] = sims[r]
        if not use_titles:                     # a unit with no paragraph rows keeps its title
            for r, (u, p) in enumerate(self.rows):
                if p < 0 and unit_sim[u] < -0.5:
                    unit_sim[u] = sims[r]
        visible = np.ones(n_units, dtype=bool)
        for u in hidden_units:
            if 0 <= u < n_units:
                visible[u] = False
        if not visible.any():
            return None

        # exact words (BM25), scaled 0..1 within this question, as a small tie-breaking bonus
        bm = self._bm25.scores(question)
        top_bm = max(bm) if bm and max(bm) > 0 else 0.0
        para_bonus = {}
        for k, r in enumerate(self._para_rows):
            para_bonus[r] = (bm[k] / top_bm) if top_bm else 0.0
        unit_bonus = np.zeros(n_units, dtype="float32")
        for r, b in para_bonus.items():
            u = self.rows[r][0]
            unit_bonus[u] = max(unit_bonus[u], b)

        combined = unit_sim + bw * unit_bonus
        combined[~visible] = -np.inf
        order = [u for u in np.argsort(-combined) if visible[u]]
        best_u = int(order[0])
        unit = self.units[best_u]

        para_scores = [0.0] * len(unit.paragraphs)
        for r, (u, p) in enumerate(self.rows):
            if u == best_u and p >= 0:
                para_scores[p] = float(sims[r]) + bw * para_bonus.get(r, 0.0)
        # the passage title matching (an FAQ question) speaks for its whole answer
        paragraphs = pick_window(unit.paragraphs, para_scores)

        top_titles = []
        for u in order[:3]:
            t = self.units[int(u)]
            top_titles.append(f"{t.doc_title}: {t.title}")
        return DocMatch(unit=unit, d=float(unit_sim[best_u]), paragraphs=paragraphs, top_titles=top_titles,
                        peak=float(unit_sim[best_u] - np.median(unit_sim[visible])))


def catalog_phrases(loader, limit: int = None) -> List[str]:
    """The store's own shopping vocabulary, most general first, de-duplicated."""
    limit = limit or config.CATALOG_MAX_ITEMS
    seen, out = set(), []

    def add(text):
        t = " ".join(str(text or "").split())
        k = t.lower()
        if t and k not in seen:
            seen.add(k)
            out.append(t)

    for c in getattr(loader, "categories", None) or []:
        add(c.get("name") if isinstance(c, dict) else getattr(c, "name", ""))
    for t in getattr(loader, "tags", None) or []:
        add(t.get("name") if isinstance(t, dict) else getattr(t, "name", ""))
    for a in (getattr(loader, "attribute_by_key", None) or {}).values():
        for term in getattr(a, "terms", ()) or ():
            add(getattr(term, "name", ""))
    newest = getattr(loader, "products_newest_first", None) or []
    products = [p for _, p in newest] if newest else (getattr(loader, "products", None) or [])
    for p in products:
        if len(out) >= limit:
            break
        add(p.get("name") if isinstance(p, dict) else getattr(p, "name", ""))
    return out[:limit]


class CatalogIndex:
    def __init__(self, phrases: List[str], vectors):
        self.phrases = phrases
        self.vectors = vectors              # (C, dim)

    @classmethod
    def build(cls, loader) -> Optional["CatalogIndex"]:
        phrases = catalog_phrases(loader)
        if not phrases:
            return None
        vecs = embed_client.embed(phrases, bulk=True)
        if vecs is None:
            return None
        return cls(phrases, vecs)

    def best(self, q_vec) -> Tuple[float, List[str]]:
        import numpy as np
        sims = self.vectors @ q_vec
        order = np.argsort(-sims)[:3]
        return float(sims[order[0]]), [self.phrases[int(i)] for i in order]
