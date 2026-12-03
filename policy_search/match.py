"""
policy_search/match.py — generic text helpers for quoting documents.

No per-topic knowledge lives here (no keyword lists, no stopwords): which
document a question belongs to is decided by doc_routing/ from the store's
own data. This module only provides:

  tokens()       lowercase words with light plural/-ing/-ed folding
  BM25           keyword relevance; common words get little weight from
                 their own frequency (IDF), so no stopword list is needed
  pick_window()  the continuous run of paragraphs to quote
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import List, Sequence

QUOTE_BUDGET = 800          # chars of quoted text per reply (fits one Instagram message with the intro)
MAX_PARAGRAPHS = 3
_K1, _B = 1.2, 0.75

_WORD_RE = re.compile(r"[a-z0-9]+")


def _fold(word: str) -> str:
    """Light plural / -ing / -ed / final-e folding.

    Not a real stemmer — it only has to fold the same way on the question and
    the document: store/stored/storing -> "stor", cookie/cookies -> "cooki",
    party/parties -> "parti", change/changed -> "chang".
    """
    if len(word) <= 3 or word.isdigit():
        return word
    w = word
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "i"
    elif w.endswith("ing") and len(w) > 5:
        w = w[:-3]
    elif w.endswith("ed") and len(w) > 4 and not w.endswith("eed"):
        w = w[:-2]
    elif w.endswith(("sses", "xes", "ches", "shes")):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "is", "us", "os")):
        w = w[:-1]
    if w.endswith("y") and len(w) > 3:
        w = w[:-1] + "i"
    if w.endswith("e") and len(w) > 4:
        w = w[:-1]
    return w


def tokens(text: str) -> List[str]:
    """Folded word tokens; one-letter fragments ("what's" -> "s") dropped."""
    words = _WORD_RE.findall((text or "").lower().replace("’", "'"))
    return [_fold(w) for w in words if len(w) > 1]


class BM25:
    """Okapi BM25 over a fixed list of texts."""

    def __init__(self, texts: Sequence[str]):
        self._docs = [tokens(t) for t in texts]
        n = len(self._docs) or 1
        df: Counter = Counter()
        for d in self._docs:
            df.update(set(d))
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self._avgdl = (sum(len(d) for d in self._docs) / n) or 1.0
        self._tf = [Counter(d) for d in self._docs]

    def scores(self, query: str) -> List[float]:
        q = set(tokens(query))
        out = []
        for tf, d in zip(self._tf, self._docs):
            dl = len(d) or 1
            s = 0.0
            for t in q:
                f = tf.get(t)
                if f:
                    s += self._idf.get(t, 0.0) * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * dl / self._avgdl))
            out.append(s)
        return out


def pick_window(paragraphs: List[str], scores: List[float],
                budget: int = QUOTE_BUDGET, max_paragraphs: int = MAX_PARAGRAPHS) -> List[str]:
    """One CONTINUOUS run of paragraphs to quote, never a pick-and-mix.

    Quoting paragraphs 1, 3 and 7 of a list would change what a document
    says ("we share with BigRock" without the other providers). So the quote
    is the window of consecutive paragraphs that contains the best-scoring
    one, fits `budget` / `max_paragraphs`, and has the highest total score;
    it can reach back to a list above the best hit. Then a lead-in ending in
    ":" just before the window comes too, and a ":" at the end always brings
    what it introduces. With no scores, it reads from the top.
    """
    n = len(paragraphs)
    if n == 0:
        return []
    scores = list(scores) + [0.0] * (n - len(scores))
    size = [len(p) + 2 for p in paragraphs]
    best = max(range(n), key=lambda i: (scores[i], -i)) if any(v > 0 for v in scores) else 0

    start, end, top = best, best, None
    for st in range(best, -1, -1):
        if best - st + 1 > max_paragraphs or (st < best and sum(size[st:best + 1]) > budget):
            break
        for en in range(best, n):
            if en - st + 1 > max_paragraphs or (en > st and sum(size[st:en + 1]) > budget):
                break
            # most total score; then the earlier start; then the longer window
            key = (round(sum(scores[st:en + 1]), 9), -st, en - st)
            if top is None or key > top:
                top, start, end = key, st, en

    if start > 0 and paragraphs[start - 1].rstrip().endswith(":"):
        start -= 1
    while end + 1 < n and paragraphs[end].rstrip().endswith(":"):
        end += 1

    out = paragraphs[start:end + 1]
    if sum(len(p) for p in out) > budget:
        out[-1] = _trim(out[-1], max(200, budget - sum(len(p) + 2 for p in out[:-1])))
    return out


def _trim(text: str, limit: int) -> str:
    """Cut at the last sentence end (or line break) before `limit`, marked with an ellipsis."""
    cut = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.;:!?](?=\s)|\n", cut)]
    end = ends[-1] if ends and ends[-1] > limit // 3 else cut.rfind(" ")
    return cut[: end if end > 0 else limit].rstrip() + " …"
