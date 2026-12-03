"""
store_docs/parse.py — turn a store's page (shipping, returns, FAQ) into
sections and FAQ question/answer pairs the chat can search and quote.

Input is the page *content* as WordPress renders it (miraq/v1/store-docs runs
the_content filters), so there is no site header/footer to strip — but there
is every page builder's markup. Handled:

  * headings <h1>–<h6>, and short all-bold lines used as headings
  * paragraphs, lists (one "- " line per item), tables (one line per row)
  * FAQ questions, from any of:
      - a heading or bold line ending in "?"
      - <details><summary>…</summary>…</details> (core Details block, many themes)
      - <dt>/<dd> definition lists
      - elements whose class marks a question: Yoast/Rank Math FAQ blocks
        (schema-faq-question, rank-math-question), Elementor accordion/toggle
        titles, generic "faq-question" / "accordion-title" / "toggle-title"
      - "Q: …" paragraphs (with "A: …" answers, also in the same paragraph)
    The answer is everything after a question up to the next question or heading.

Text that a builder puts straight into a <div> (no <p>) is kept too: loose
text is flushed as a paragraph whenever a container element closes.

parse_page() never raises on odd HTML; at worst it returns fewer pieces.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "form", "button", "select",
              "iframe", "nav", "textarea", "object"}
_VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area", "base", "embed"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCK_TAGS = _HEADINGS | {"p", "li", "summary", "dt", "dd", "blockquote", "figcaption", "pre"}
_FLUSH_TAGS = {"div", "section", "article", "details", "header", "footer", "main", "aside",
               "figure", "ul", "ol", "table", "dl", "tbody", "thead"}
_BOLD_TAGS = {"strong", "b"}
# text inside these continues the open <li>/<dd>/<blockquote> instead of starting a new block
_CONTINUE_IN = {"li", "dd", "blockquote", "summary", "dt"}
_QUESTION_CLASS_RE = re.compile(
    r"(?i)(?:schema-faq-question|rank-math-question|faq[-_]?question|faq[-_]?title|"
    r"accordion[-_]?title|elementor-tab-title|elementor-toggle-title|toggle[-_]?title|"
    r"wp-block-yoast-faq-block__question|ub-faq-question)"
)
_Q_PREFIX_RE = re.compile(r"^\s*(?:Q|Ques|Question)\s*\d*\s*[:.)\-–]\s*", re.I)
_A_PREFIX_RE = re.compile(r"^\s*(?:A|Ans|Answer)\s*[:.)\-–]\s*", re.I)
_INLINE_A_RE = re.compile(r"\s+(?:A|Ans|Answer)\s*[:.)\-–]\s+", re.I)

Block = Tuple[str, str, int]   # (kind, text, heading level or 0); kind: h, q, b, p, li


def _clean(text: str) -> str:
    text = text.replace("\xa0", " ").replace("​", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


class _PageBlocks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: List[Tuple[str, bool]] = []      # (tag, skipped)
        self.blocks: List[Block] = []
        self.cur: Optional[dict] = None
        self.loose: List[str] = []
        self.row: Optional[List[str]] = None
        self.cell: Optional[List[str]] = None
        self.bold = 0

    # ── helpers ──
    def _skipping(self) -> bool:
        return any(s for _, s in self.stack)

    def _emit(self, kind: str, text: str, level: int = 0) -> None:
        text = _clean(text)
        if text:
            self.blocks.append((kind, text, level))

    def _flush_loose(self) -> None:
        if self.loose:
            self._emit("p", "".join(self.loose))
            self.loose = []

    def _flush_cur(self) -> None:
        c = self.cur
        self.cur = None
        if not c:
            return
        text = _clean("".join(c["parts"]))
        if not text:
            return
        kind = c["kind"]
        if kind == "p" and c["chars"] and c["bold_chars"] >= 0.9 * c["chars"] and len(text) <= 150:
            kind = "b"
        self._emit(kind, text, c["level"])

    def _add_text(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)
        elif self.cur is not None:
            self.cur["parts"].append(data)
            n = len(data.strip())
            self.cur["chars"] += n
            if self.bold:
                self.cur["bold_chars"] += n
        else:
            self.loose.append(data)

    # ── parser callbacks ──
    def handle_starttag(self, tag, attrs):
        if tag == "br":
            if not self._skipping():
                self._add_text("\n")
            return
        if tag in _VOID:
            return
        cls = dict(attrs).get("class") or ""
        skip = tag in _SKIP_TAGS
        is_q = tag in ("summary", "dt") or bool(_QUESTION_CLASS_RE.search(cls))
        self.stack.append((tag, skip))
        if self._skipping():
            return
        if tag in _BOLD_TAGS:
            self.bold += 1
        if tag == "tr":
            self._flush_cur()
            self._flush_loose()
            self.row = []
            return
        if tag in ("td", "th") and self.row is not None:
            self.cell = []
            return
        if is_q or tag in _BLOCK_TAGS:
            c = self.cur
            if c and not is_q and tag not in _HEADINGS and c["tag"] in _CONTINUE_IN:
                c["parts"].append("\n")          # <p> inside <li>/<dd>: same block
                return
            self._flush_cur()
            self._flush_loose()
            if tag in _HEADINGS:
                kind, level = "h", int(tag[1])
            elif is_q:
                kind, level = "q", 0
            elif tag == "li":
                kind, level = "li", 0
            else:
                kind, level = "p", 0
            self.cur = {"kind": kind, "level": level, "tag": tag, "depth": len(self.stack),
                        "parts": [], "chars": 0, "bold_chars": 0}
        elif tag in _FLUSH_TAGS and self.cur is None:
            self._flush_loose()

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                was_skipping = self._skipping()
                del self.stack[i:]
                break
        else:
            return
        if was_skipping and self._skipping():
            return
        if tag in _BOLD_TAGS and self.bold:
            self.bold -= 1
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(_clean("".join(self.cell)))
            self.cell = None
            return
        if tag == "tr" and self.row is not None:
            self._emit("li", " – ".join(c for c in self.row if c))
            self.row = None
            return
        if self.cur is not None and len(self.stack) < self.cur["depth"]:
            self._flush_cur()
        elif tag in _FLUSH_TAGS and self.cur is None:
            self._flush_loose()

    def handle_data(self, data):
        if not self._skipping():
            self._add_text(data)

    def close(self):
        super().close()
        self._flush_cur()
        self._flush_loose()


def page_blocks(html: str) -> List[Block]:
    p = _PageBlocks()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        p._flush_cur()
        p._flush_loose()
    return p.blocks


# ── FAQ pairs and sections ───────────────────────────────────────────────────

def _question_text(block: Block, next_block: Optional[Block]) -> Optional[str]:
    kind, text, _ = block
    if kind == "q":
        return _Q_PREFIX_RE.sub("", text).strip() or None
    if _Q_PREFIX_RE.match(text) and kind in ("p", "b", "h"):
        q = _INLINE_A_RE.split(_Q_PREFIX_RE.sub("", text), maxsplit=1)[0].strip()
        return q or None
    if kind in ("h", "b") and text.endswith("?"):
        return text
    # a short plain paragraph that is just a question, followed by its answer
    if (kind == "p" and text.endswith("?") and len(text) <= 150 and "\n" not in text
            and next_block is not None and next_block[0] in ("p", "li")):
        return text
    return None


def _merge_lists(blocks: List[Block]) -> List[str]:
    """Paragraph texts, with consecutive list items joined into one "- " paragraph."""
    out: List[str] = []
    items: List[str] = []
    for kind, text, _ in blocks:
        if kind == "li":
            items.append(text)
            continue
        if items:
            out.append("\n".join(f"- {x}" for x in items))
            items = []
        out.append(_A_PREFIX_RE.sub("", text) if not out else text)
    if items:
        out.append("\n".join(f"- {x}" for x in items))
    return [p for p in out if p.strip()]


def parse_page(html: str, page_title: str) -> Dict[str, list]:
    """{"sections": [{"title","heading","paragraphs"}], "faq": [{"question","answer"}]}"""
    blocks = page_blocks(html)
    consumed = set()
    faq: List[dict] = []

    i = 0
    while i < len(blocks):
        q = _question_text(blocks[i], blocks[i + 1] if i + 1 < len(blocks) else None)
        if not q:
            i += 1
            continue
        answer_blocks: List[Block] = []
        kind, text, _ = blocks[i]
        inline = _INLINE_A_RE.split(_Q_PREFIX_RE.sub("", text), maxsplit=1) if _Q_PREFIX_RE.match(text) else []
        if len(inline) == 2 and inline[1].strip():
            answer_blocks.append(("p", inline[1].strip(), 0))
        j = i + 1
        while j < len(blocks):
            nxt = blocks[j]
            if nxt[0] == "h" and not nxt[1].endswith("?"):
                break                                   # a new topic heading
            if _question_text(nxt, blocks[j + 1] if j + 1 < len(blocks) else None):
                break
            if nxt[0] == "b" and len(nxt[1]) <= 80 and not nxt[1].endswith((".", ":")):
                break                                   # bold sub-heading
            answer_blocks.append(nxt)
            j += 1
        answer = _merge_lists(answer_blocks)
        if answer:
            faq.append({"question": q, "answer": answer})
            consumed.update(range(i, j))
        i = j if answer else i + 1

    sections: List[dict] = []
    cur = {"title": page_title, "heading": None, "blocks": []}
    for idx, blk in enumerate(blocks):
        if idx in consumed:
            continue
        kind, text, _ = blk
        if kind == "h" or (kind == "b" and len(text) <= 80 and not text.endswith((".", "?"))):
            if cur["blocks"] or cur["heading"]:
                sections.append(cur)
            cur = {"title": text.rstrip(":"), "heading": text, "blocks": []}
            continue
        cur["blocks"].append(blk)
    sections.append(cur)

    out_sections = []
    for s in sections:
        paras = _merge_lists(s["blocks"])
        if paras:
            out_sections.append({"title": s["title"], "heading": s["heading"], "paragraphs": paras})
    return {"sections": out_sections, "faq": faq}
