"""
policy_search/match.py — generic text helpers for quoting documents.

No per-topic knowledge lives here (no keyword lists, no stopwords): which
document a question belongs to is decided by doc_routing/ from the store's
own data. This module only provides:

  tokens()       lowercase words with light plural/-ing/-ed folding
  BM25           keyword relevance; common words get little weight from
                 their own frequency (IDF), so no stopword list is needed
  split_pieces() a passage's paragraphs as the pieces that are searched and
                 quoted: a prose paragraph, one line of a list or table,
                 one line of a paragraph written with line breaks, or a few
                 sentences of a very long paragraph
  pick_window()  the continuous run of pieces to quote (scores only)
  whole_lists()  widen a scores-only run that spans 2+ items of a list to the list
  expand()       widen a run so it reads correctly (intro line, ":" lines)
  quote_chunks() the run as quote text, in reply-sized chunks

Every parser (HTML pages, Shopify policies, .docx) gives a passage as
paragraphs, with a list or table as ONE paragraph of "- " lines. Splitting
those lines here is what lets a question about one item of a list get that
item, whatever the document's format.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import List, NamedTuple, Sequence, Tuple

QUOTE_BUDGET = 1600         # chars of quoted text per reply; longer answers continue with "Show more"
QUOTE_MAX = 2000            # ... but an answer that fits this is sent whole, and the last part of a
                            # longer one is never a sliver: a small leftover joins the part before it
WINDOW_BUDGET = 800         # the scores-only window (no LLM): as before, at most this much
MAX_PIECES = 3              # ... and at most this many pieces
LONG_PARAGRAPH = 700        # prose longer than this is searched a few sentences at a time
_PART_SIZE = 400            # target size of those sentence groups
OMITTED = "…"               # marks text left out of a quote (part of a list or paragraph)
LEAD_MAX = 250              # an intro kept above part of a list: longer ones keep only their last sentence(s)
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


class Piece(NamedTuple):
    text: str
    para: int       # which paragraph of the passage it comes from
    kind: str       # "para" a whole paragraph | "item" one "- " line | "part" a line, or sentences, of a paragraph
    line: int = 0   # for "part": which line of its paragraph (parts of one line are its sentence groups)


def _is_list(paragraph: str) -> bool:
    lines = [ln for ln in paragraph.split("\n") if ln.strip()]
    return len(lines) > 1 and all(ln.lstrip().startswith("- ") for ln in lines)


_SENTENCE_END_RE = re.compile(r"(?<=[.;!?])\s+")


def _sentence_groups(text: str, size: int) -> List[str]:
    """Consecutive sentences, about `size` chars a group; a sentence longer
    than that is its own group. Nothing is dropped or reworded."""
    groups, cur = [], ""
    for sent in _SENTENCE_END_RE.split(text.strip()):
        if cur and len(cur) + 1 + len(sent) > size:
            groups.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}" if cur else sent
    if cur:
        groups.append(cur)
    return groups


def split_pieces(paragraphs: Sequence[str]) -> List[Piece]:
    out: List[Piece] = []
    for pi, p in enumerate(paragraphs):
        p = (p or "").strip()
        if not p:
            continue
        if _is_list(p):
            out.extend(Piece(ln.strip(), pi, "item") for ln in p.split("\n") if ln.strip())
            continue
        # A paragraph written with line breaks (Shopify's policy editor puts a
        # whole page's paragraphs, or a label and its text, in one paragraph
        # that way): each line is a piece of its own, so the line that answers
        # can be found and quoted. A long line is split at its sentences.
        lines = [ln.strip() for ln in p.split("\n") if ln.strip()]
        groups = [(li, g) for li, ln in enumerate(lines)
                  for g in (_sentence_groups(ln, _PART_SIZE) if len(ln) > LONG_PARAGRAPH else [ln])]
        if len(groups) == 1:
            out.append(Piece(p, pi, "para"))
        else:
            out.extend(Piece(g, pi, "part", li) for li, g in groups)
    return out


def _block(pieces: Sequence[Piece], k: int) -> Tuple[int, int]:
    """First and last piece of the paragraph (list / long paragraph) piece k is in."""
    a = b = k
    while a > 0 and pieces[a - 1].para == pieces[k].para:
        a -= 1
    while b + 1 < len(pieces) and pieces[b + 1].para == pieces[k].para:
        b += 1
    return a, b


def pick_window(pieces: Sequence[Piece], scores: Sequence[float],
                budget: int = WINDOW_BUDGET, max_pieces: int = MAX_PIECES) -> Tuple[int, int]:
    """One CONTINUOUS run of pieces (first, last), never a pick-and-mix.

    Quoting items 1, 3 and 7 of a list would change what a document says
    ("we share with BigRock" without the other providers). So the run is the
    window of consecutive pieces that contains the best-scoring one, fits
    `budget` / `max_pieces`, and has the highest total score. With no scores,
    it reads from the top. Used when the LLM can't choose (doc_routing/pick.py).
    """
    n = len(pieces)
    if n == 0:
        return 0, -1
    scores = list(scores) + [0.0] * (n - len(scores))
    size = [len(p.text) + 2 for p in pieces]
    best = max(range(n), key=lambda i: (scores[i], -i)) if any(v > 0 for v in scores) else 0

    start, end, top = best, best, None
    for st in range(best, -1, -1):
        if best - st + 1 > max_pieces or (st < best and sum(size[st:best + 1]) > budget):
            break
        for en in range(best, n):
            if en - st + 1 > max_pieces or (en > st and sum(size[st:en + 1]) > budget):
                break
            # most total score; then the earlier start; then the longer window
            key = (round(sum(scores[st:en + 1]), 9), -st, en - st)
            if top is None or key > top:
                top, start, end = key, st, en
    return start, end


def whole_lists(pieces: Sequence[Piece], start: int, end: int) -> Tuple[int, int]:
    """A scores-only run (no LLM) covering two or more items of one list is
    about that list, not one item: widen it to the whole list (expand() then
    brings its intro, quote_chunks() its "Show more"). A run on one item, or
    on prose, is left alone."""
    if start > end:
        return start, end
    k = start
    while k <= end:
        if pieces[k].kind == "item":
            a, b = _block(pieces, k)
            if min(b, end) - max(a, start) + 1 >= 2:
                start, end = min(start, a), max(end, b)
            k = b + 1
        else:
            k += 1
    return start, end


_CELL_SEP = " – "            # how both parsers join a table row's cells


def _table_shaped(pieces: Sequence[Piece], a: int, b: int) -> bool:
    """Every line of the list a..b has the same number (>= 1) of cell
    separators: a table, whose first line is its header row."""
    counts = {pieces[k].text.count(_CELL_SEP) for k in range(a, b + 1)}
    return b > a and len(counts) == 1 and counts.pop() >= 1


def expand(pieces: Sequence[Piece], start: int, end: int) -> Tuple[int, int, Tuple[int, ...]]:
    """(first, last, leads) so the quote reads as the document does:
      * a line ending in ":" brings what it introduces (a whole list, or the
        next paragraph);
      * part of a list keeps what explains it, as `leads` quoted above a
        "…": the line introducing the list (ends in ":"), and a table's
        header row. When the run starts right after them they are simply
        part of the run."""
    n = len(pieces)
    if n == 0 or start > end:
        return start, end, ()
    start, end = max(0, start), min(n - 1, end)
    while end + 1 < n and pieces[end].text.rstrip().endswith(":"):
        end += 1
        if pieces[end].kind == "item":
            end = _block(pieces, end)[1]
    leads: Tuple[int, ...] = ()
    first = start
    if pieces[start].kind == "item":
        a, b = _block(pieces, start)
        first = a
        if start > a and _table_shaped(pieces, a, b):
            if start == a + 1:
                start = a
            else:
                leads = (a,)
    before = first - 1
    if before >= 0 and pieces[before].kind != "item" and pieces[before].text.rstrip().endswith(":"):
        if start == first:
            start = before
        else:
            leads = (before,) + leads
    return start, end, leads


def _lead_text(piece: Piece) -> str:
    """An intro kept above part of a list, shortened to the sentence(s) that
    introduce it when it is long — still the document's words, the cut marked."""
    if piece.kind == "item" or len(piece.text) <= LEAD_MAX:
        return piece.text
    sentences = _SENTENCE_END_RE.split(piece.text.strip())
    kept = [sentences.pop()]
    while sentences and len(sentences[-1]) + 1 + sum(len(x) + 1 for x in kept) <= LEAD_MAX:
        kept.insert(0, sentences.pop())
    return f"{OMITTED} " + " ".join(kept) if sentences else piece.text


def quote_chunks(pieces: Sequence[Piece], start: int, end: int, leads: Sequence[int] = (),
                 budget: int = QUOTE_BUDGET, max_len: int = QUOTE_MAX) -> List[str]:
    """The run start..end as quote text, word for word, cut into chunks of at
    most `budget` chars between pieces (a single longer piece: between its
    sentences). Text left out at either end of a list or long paragraph is
    marked with OMITTED; `leads` (expand()) come first, then OMITTED. OMITTED
    stands on its own line, a blank line away from list lines, so a markdown
    list after it still starts a list.

    `budget` is the size a part aims for; `max_len` what one reply may hold:
    a whole answer up to max_len is one part, and a leftover that would make
    a last part on its own joins the part before it when they fit max_len
    together (no "Show more" that shows one line)."""
    if start > end:
        return []
    lines: List[Tuple[str, str]] = []       # (separator before, text)
    for i, k in enumerate(leads):
        sep = "" if i == 0 else ("\n" if pieces[leads[i - 1]].para == pieces[k].para else "\n\n")
        lines.append((sep, _lead_text(pieces[k])))
    if leads:
        lines.append(("\n\n", OMITTED))
    elif pieces[start].kind != "para" and _block(pieces, start)[0] < start:
        lines.append(("", OMITTED))
    for k in range(start, end + 1):
        p = pieces[k]
        if not lines:
            sep = ""
        elif k > start and pieces[k - 1].para == p.para:
            sep = "\n" if p.kind == "item" or pieces[k - 1].line != p.line else " "
        elif lines[-1][1] == OMITTED and p.kind == "item":
            sep = "\n\n"
        elif lines[-1][1] == OMITTED and p.kind == "part":
            sep = " "
        else:
            sep = "\n\n"
        lines.append((sep, p.text))
    if pieces[end].kind != "para" and _block(pieces, end)[1] > end:
        lines.append(("\n\n" if pieces[end].kind == "item" else " ", OMITTED))

    max_len = max(max_len, budget)
    whole = "".join(f"{sep}{text}" for sep, text in lines)
    if len(whole) <= max_len:
        return [whole]

    chunks, joins, cur = [], [], ""            # joins[i]: the separator lost where part i begins
    for sep, text in lines:
        for part in ([text] if len(text) <= budget else _sentence_groups(text, budget)):
            if cur and len(cur) + len(sep) + len(part) > budget:
                chunks.append(cur)
                joins.append(sep)
                cur, sep = part, ""
            else:
                cur = f"{cur}{sep}{part}" if cur else part
            sep = " "                               # between sentence groups of one long piece
    if cur:
        chunks.append(cur)
    if len(chunks) > 1 and len(chunks[-2]) + len(joins[-1]) + len(chunks[-1]) <= max_len:
        chunks[-2:] = [chunks[-2] + joins[-1] + chunks[-1]]
    return chunks
