"""
policy_search/match.py — find the part of the privacy policy that answers a
shopper's question.

Deterministic on purpose: the reply quotes legal text, so the same question
must always land on the same paragraphs, and a test set can pin that down.

  score(section) = alias hits for that section   (aliases.py, hand-written)
                 + best BM25 score of its paragraphs against the question

The winning section's best 1–3 paragraphs are returned in document order,
capped at QUOTE_BUDGET characters so a reply fits one Instagram message
(1,000 chars) with the intro and link around it.

Nothing confident enough -> None. The caller then says it couldn't find that
in the policy and links the whole document; it never quotes a weak match.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from chat_logger import get_logger
from policy_search.aliases import SECTION_ALIASES
from policy_search.document import PolicyDoc, Section

logger = get_logger("miraq_chat")

QUOTE_BUDGET = 800          # chars of quoted policy text per reply
MAX_PARAGRAPHS = 3
MIN_SCORE = 2.0             # below this, no answer is better than a weak one
_K1, _B = 1.2, 0.75

_STOPWORDS = frozenset("""
a about above after again all am an and any are as at be been being before both but by
can could did do does doing don down during each few for from further had has have having
he her here hers him his how i if in into is it its itself just let me more most my myself
no nor not of off on once only or other our ours out over own same she should so some such
than that the their them then there these they this those through to too under until up
very was we were what when where which while who whom why will with would you your yours
yourself please tell know want wanna need hi hello hey thanks thank ok okay u ur also
miraq shopper bot chatbot assistant policy privacy
""".split())

_WORD_RE = re.compile(r"[a-z0-9]+")


def _fold(word: str) -> str:
    """Light plural / -ing / -ed / final-e folding.

    Not a real stemmer — it only has to fold the same way on the question,
    the policy text and the aliases: store/stored/storing -> "stor",
    cookie/cookies -> "cooki", party/parties -> "parti", change/changed -> "chang".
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


def _words(text: str) -> List[str]:
    return _WORD_RE.findall((text or "").lower().replace("’", "'"))


def tokens(text: str) -> List[str]:
    """All folded word tokens, stopwords kept (for phrase matching)."""
    return [_fold(w) for w in _words(text)]


def content_tokens(text: str) -> List[str]:
    """Folded tokens minus stopwords (checked before folding: "this" is not "thi")."""
    out = []
    for w in _words(text):
        if w in _STOPWORDS or len(w) < 2:      # "what's" -> "what" + a stray "s"
            continue
        f = _fold(w)
        if f not in _STOPWORDS:
            out.append(f)
    return out


def _contains_phrase(hay: Sequence[str], needle: Sequence[str]) -> bool:
    n = len(needle)
    if n == 0 or n > len(hay):
        return False
    first = needle[0]
    for i in range(len(hay) - n + 1):
        if hay[i] == first and list(hay[i:i + n]) == list(needle):
            return True
    return False


@dataclass(frozen=True)
class Match:
    section: Section
    paragraphs: List[str]
    score: float
    alias_hits: Tuple[str, ...]


class PolicyIndex:
    """Built once per loaded PolicyDoc.

    Also used for a store's own pages (store_docs/search.py), which pass their
    own `aliases` ({} = none), a `title_weight` > 1 so an FAQ question counts
    more than its answer, and their own `min_score`.
    """

    def __init__(self, doc: PolicyDoc, aliases: Optional[Dict[str, List[str]]] = None,
                 title_weight: int = 1, min_score: float = MIN_SCORE):
        self.doc = doc
        self.min_score = min_score
        self._aliases = self._resolve_aliases(doc, SECTION_ALIASES if aliases is None else aliases)

        # One BM25 "document" per paragraph; the section title rides along so
        # a paragraph under "Data Retention" matches "retention" even if the
        # word isn't in the paragraph itself.
        self._paras: List[Tuple[Section, int, List[str]]] = []
        for s in doc.sections:
            # A section with no heading of its own (a store page's untitled
            # opening) gets no title words: the page title would otherwise pull
            # every question about the page to its first paragraph.
            title_toks = content_tokens(s.title) * max(1, title_weight) if s.heading else []
            for i, p in enumerate(s.paragraphs):
                self._paras.append((s, i, content_tokens(p) + title_toks))

        n = len(self._paras) or 1
        df: Counter = Counter()
        for _, _, toks in self._paras:
            df.update(set(toks))
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self._avgdl = (sum(len(t) for _, _, t in self._paras) / n) or 1.0
        self._tf = [Counter(t) for _, _, t in self._paras]

    # ── aliases ───────────────────────────────────────────────────────────
    @staticmethod
    def _resolve_aliases(doc: PolicyDoc, aliases: Dict[str, List[str]]) -> Dict[str, List[List[str]]]:
        out: Dict[str, List[List[str]]] = {}
        unmatched = []
        for key, words in aliases.items():
            sec = None
            if key.startswith("title:"):
                for want in key[len("title:"):].split("|"):      # alternatives, first match wins
                    want = want.strip().lower()
                    sec = next((s for s in doc.sections if want and want in s.title.lower()), None)
                    if sec is not None:
                        break
            else:
                sec = doc.section(key)
            if sec is None:
                unmatched.append(key)
                continue
            have = out.setdefault(sec.id, [])
            for w in words:
                t = tokens(w)
                if t and t not in have:   # "log"/"logs" fold to one alias, counted once
                    have.append(t)
        if unmatched:
            logger.warning(f"PolicySearch: {len(unmatched)} alias key(s) match no section — ignored: {unmatched}")
        return out

    def _alias_score(self, section_id: str, q_tokens: List[str]) -> Tuple[float, List[str]]:
        score, hits = 0.0, []
        for phrase in self._aliases.get(section_id, []):
            if _contains_phrase(q_tokens, phrase):
                # one word = MIN_SCORE (enough on its own once the message is
                # already known to be a privacy question); phrases count more
                score += 1.0 + len(phrase)
                hits.append(" ".join(phrase))
        return score, hits

    # ── BM25 ──────────────────────────────────────────────────────────────
    def _bm25(self, idx: int, q: List[str]) -> float:
        tf = self._tf[idx]
        dl = len(self._paras[idx][2]) or 1
        s = 0.0
        for t in set(q):
            f = tf.get(t)
            if not f:
                continue
            s += self._idf.get(t, 0.0) * f * (_K1 + 1) / (f + _K1 * (1 - _B + _B * dl / self._avgdl))
        return s

    # ── public ────────────────────────────────────────────────────────────
    def search(self, question: str) -> Optional[Match]:
        q_all = tokens(question)
        q = content_tokens(question)
        if not q_all:
            return None

        para_scores = [self._bm25(i, q) for i in range(len(self._paras))] if q else [0.0] * len(self._paras)
        best_para: Dict[str, float] = {}
        for (sec, _, _), sc in zip(self._paras, para_scores):
            best_para[sec.id] = max(best_para.get(sec.id, 0.0), sc)

        ranked = []
        for sec in self.doc.sections:
            a_score, hits = self._alias_score(sec.id, q_all)
            total = a_score + best_para.get(sec.id, 0.0)
            if total > 0:
                ranked.append((total, a_score, sec, hits))
        if not ranked:
            return None
        ranked.sort(key=lambda r: (-r[0], self.doc.sections.index(r[2])))
        total, a_score, sec, hits = ranked[0]
        if total < self.min_score:
            return None

        # A heading with no text of its own (e.g. "2. Information We Collect"
        # when it only introduces 2.1–2.6): answer from its best child.
        if not sec.paragraphs:
            kids = [k for k in self.doc.children(sec.id) if k.paragraphs]
            if not kids:
                return None
            if a_score > 0:
                # Asked about the heading's topic as a whole ("what data do
                # you collect"): start at its first subsection.
                sec = kids[0]
            else:
                sec = max(kids, key=lambda k: (best_para.get(k.id, 0.0), -self.doc.sections.index(k)))

        paras = self._pick_paragraphs(sec, para_scores)
        if not paras:
            return None
        return Match(section=sec, paragraphs=paras, score=round(total, 3), alias_hits=tuple(hits))

    def lead(self, sec: Section) -> Optional[Match]:
        """The opening paragraphs of a section (a general question about the
        whole page, e.g. "what's your return policy?")."""
        paras = self._pick_paragraphs(sec, [0.0] * len(self._paras))
        return Match(section=sec, paragraphs=paras, score=0.0, alias_hits=()) if paras else None

    def _pick_paragraphs(self, sec: Section, para_scores: List[float]) -> List[str]:
        idxs = [(i, para_scores[k]) for k, (s, i, _) in enumerate(self._paras) if s.id == sec.id]
        if not idxs:
            return []
        if any(sc > 0 for _, sc in idxs):
            order = [i for i, sc in sorted(idxs, key=lambda x: (-x[1], x[0])) if sc > 0]
            # Keep going in document order after the best hit when the hits run
            # out — a short lead-in paragraph usually needs the one after it.
            rest = [i for i, _ in idxs if i not in order and i > order[0]]
            order += rest
        else:
            order = [i for i, _ in idxs]  # alias-only match: read from the top

        chosen: List[int] = []
        used = 0
        for i in order:
            text = sec.paragraphs[i]
            if not chosen:
                chosen.append(i)
                used = len(text)
                continue
            if len(chosen) >= MAX_PARAGRAPHS or used + len(text) + 2 > QUOTE_BUDGET:
                continue
            chosen.append(i)
            used += len(text) + 2

        out = [sec.paragraphs[i] for i in sorted(chosen)]
        if len(out) == 1 and len(out[0]) > QUOTE_BUDGET:
            out[0] = _trim(out[0], QUOTE_BUDGET)
        return out


def _trim(text: str, limit: int) -> str:
    """Cut at the last sentence end (or line break) before `limit`, marked with an ellipsis."""
    cut = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.;:!?](?=\s)|\n", cut)]
    end = ends[-1] if ends and ends[-1] > limit // 3 else cut.rfind(" ")
    return cut[: end if end > 0 else limit].rstrip() + " …"


_GENERAL_WORDS = frozenset(tokens(
    "privacy policy notice statement your the a show me see read link give send where is what "
    "can i about tell open view full data protection get have do you share please policies "
    "terms want to"
))


def is_general_request(question: str) -> bool:
    """'show me your privacy policy', 'privacy policy?' — the whole doc, not a section."""
    toks = tokens(question)
    return bool(toks) and all(t in _GENERAL_WORDS for t in toks)


_index_cache: Dict[int, PolicyIndex] = {}


def index_for(doc: PolicyDoc) -> PolicyIndex:
    key = id(doc)
    idx = _index_cache.get(key)
    if idx is None or idx.doc is not doc:
        _index_cache.clear()
        idx = _index_cache[key] = PolicyIndex(doc)
    return idx
