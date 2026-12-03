"""
policy_search/source.py — turn the privacy policy document into the JSON
copy the chat quotes from (see document.py for the JSON shape).

Sources, picked by file extension:
  .docx         the Word file the policy is written in (POLICY_SOURCE_FILE)
  .html / .htm  a saved copy of the published page
  .txt / .md    plain text
plus the live page itself (import_policy.py --url).

Headings become sections:
  * a heading whose text starts with a number: "6. Data Retention…",
    "2.1 Public Store…"
  * in Word, a paragraph in a Heading style whose number comes from Word's
    automatic numbering (the number isn't in the text) gets that number
    worked out here: Heading 1 -> 1, 2, 3…; Heading 2 under it -> 2.1, 2.2…
  * a heading with no number at all, between two numbered ones, becomes a
    subsection of the numbered section above it ("Authentication for Order
    Information" under 4)
Paragraphs are paragraphs; a bulleted/numbered list or a table becomes one
paragraph of "- " lines.

HTML: only text inside <main>/<article> is read when the page has one, and
anything inside header/footer/nav/aside/form or an element whose class names a
header, footer, menu, sidebar or widget is skipped.

check() lists what looks wrong (no numbered sections, a section with no text);
callers refuse to use a document that has problems.

Standard library only — nothing extra to install on the server.
"""

from __future__ import annotations

import os
import re
import zipfile
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

_NUMBERED_RE = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})*)\.?\s+(\S.*)$")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_UPDATED_RE = re.compile(r"(?i)last\s+(?:updated|modified|revised)\s*(?:on)?\s*[:\-–]?\s*"
                         r"([A-Za-z0-9 ,]{4,30}?\d{4})")
# A paragraph that starts with a typed bullet ("• BigRock: …") is a list item:
# Word files often use typed bullets instead of a real list.
_TYPED_BULLET_RE = re.compile(r"^\s*[•·▪◦‣●○■□➢➤✓✔]\s*")

_SKIP_TAGS = {"header", "footer", "nav", "aside", "form", "script", "style", "noscript", "svg",
              "button", "select", "template"}
_SKIP_CLASS_RE = re.compile(r"(?i)(?:^|[\s_-])(?:header|footer|menu|nav|navbar|sidebar|widget|"
                            r"breadcrumbs?|cookie|share|social|comments?)(?:$|[\s_-])")
_BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "blockquote", "dd", "dt"}
_VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area", "base", "embed"}


def _clean(text: str) -> str:
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


class _Blocks(HTMLParser):
    """Flatten a page into (kind, text, anchor_id) blocks in reading order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: List[Tuple[str, bool]] = []   # (tag, skipped)
        self.blocks: List[Tuple[str, str, Optional[str], bool]] = []  # kind, text, id, in_main
        self._buf: Optional[List[str]] = None
        self._kind = ""
        self._id: Optional[str] = None
        self._cell: Optional[List[str]] = None
        self._cells: List[str] = []
        self.has_main = False

    def _skipping(self) -> bool:
        return any(s for _, s in self.stack)

    def _in_main(self) -> bool:
        return any(t in ("main", "article") for t, _ in self.stack)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "br" and self._buf is not None:
            self._buf.append("\n")
        if tag in _VOID:
            return
        skip = tag in _SKIP_TAGS or bool(_SKIP_CLASS_RE.search(a.get("class") or "")) \
            or (a.get("role") or "") in ("navigation", "banner", "contentinfo")
        self.stack.append((tag, skip))
        if tag in ("main", "article"):
            self.has_main = True
        if self._skipping():
            return
        if tag in ("td", "th") and self._kind == "tr":
            self._cell = []
        elif tag in _BLOCK_TAGS and self._buf is None:
            self._buf, self._kind, self._id, self._cells = [], tag, a.get("id"), []
        elif self._buf is not None and self._kind.startswith("h") and not self._id and a.get("id"):
            self._id = a.get("id")

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        # pop to the matching tag (tolerates unclosed <p>/<li>)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                in_main = self._in_main()
                del self.stack[i:]
                break
        else:
            return
        if tag in ("td", "th") and self._cell is not None:
            self._cells.append(_clean("".join(self._cell)))
            self._cell = None
            return
        if self._buf is not None and tag == self._kind:
            if self._kind == "tr":
                text = " – ".join(c for c in self._cells if c)
            else:
                text = _clean("".join(self._buf))
            if text:
                kind = "h" if tag[0] == "h" and tag[1:].isdigit() else ("li" if tag in ("li", "tr", "dd", "dt") else "p")
                self.blocks.append((kind, text, self._id, in_main or self._in_main()))
            self._buf, self._kind, self._id = None, "", None

    def handle_data(self, data):
        if self._skipping():
            return
        if self._cell is not None:
            self._cell.append(data)
        elif self._buf is not None:
            self._buf.append(data)


def blocks_from_html(html: str) -> Tuple[List[Tuple[str, str, Optional[str]]], str]:
    p = _Blocks()
    p.feed(html)
    p.close()
    blocks = [(k, t, i) for k, t, i, m in p.blocks if m or not p.has_main]
    full_text = "\n".join(t for _, t, _ in blocks)
    return blocks, full_text


def blocks_from_text(text: str) -> Tuple[List[Tuple[str, str, Optional[str]]], str]:
    blocks = []
    for chunk in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = [l.rstrip() for l in chunk.split("\n") if l.strip()]
        if not lines:
            continue
        # a heading line may be followed directly by its first paragraph
        first = lines[0].strip()
        if first.startswith("#") or (_NUMBERED_RE.match(first) and len(first) < 120):
            blocks.append(("h", first.lstrip("#").strip(), None))
            lines = lines[1:]
        if lines:
            if all(l.lstrip().startswith(("-", "*", "•")) for l in lines):
                for l in lines:
                    blocks.append(("li", l.lstrip()[1:].strip(), None))
            else:
                blocks.append(("p", _clean(" ".join(l.strip() for l in lines)), None))
    return blocks, text


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def build_policy(blocks, full_text: str, url: str, default_title: Optional[str] = None) -> dict:
    """Blocks -> the JSON shape in policy_search/document.py.

    Two layouts:
      numbered    some heading starts with a number ("1. Introduction"): the
                  privacy-policy layout — numbered sections, unnumbered
                  subheadings under them, text before section 1 ignored.
      plain       no numbered headings (most documents): every heading starts
                  a section; text before the first heading is an "intro"
                  section. A document with no headings at all is one section.
    A Word "Title" paragraph ("t") names the document and is never a section.
    """
    if not any(k == "h" and _NUMBERED_RE.match(t) for k, t, _ in blocks):
        return _build_plain(blocks, full_text, url, default_title)

    sections: List[dict] = []
    current: Optional[dict] = None
    last_numbered_top: Optional[str] = None
    pending_unnumbered: List[dict] = []
    title = None
    list_buf: List[str] = []

    def flush_list():
        nonlocal list_buf
        if list_buf and current is not None:
            current["paragraphs"].append("\n".join(f"- {x}" for x in list_buf))
        list_buf = []

    for kind, text, anchor in blocks:
        if kind == "t":
            title = title or text
            continue
        if kind == "h":
            m = _NUMBERED_RE.match(text)
            if m:
                flush_list()
                # unnumbered subheadings seen since the last numbered section are
                # real only if another numbered section follows them
                sections.extend(pending_unnumbered)
                pending_unnumbered = []
                number, name = m.group(1), m.group(2).strip()
                parent = number.rsplit(".", 1)[0] if "." in number else None
                current = {"id": number, "number": number, "title": name, "heading": text,
                           "anchor": anchor, "parent": parent, "paragraphs": []}
                sections.append(current)
                if parent is None:
                    last_numbered_top = number
            elif current is None:
                if title is None and "privacy" in text.lower():
                    title = text
            else:
                flush_list()
                parent = last_numbered_top
                current = {"id": f"{parent}-{_slug(text)}" if parent else _slug(text),
                           "number": None, "title": text, "heading": text, "anchor": anchor,
                           "parent": parent, "paragraphs": []}
                pending_unnumbered.append(current)
        elif current is not None:
            if kind == "p" and _TYPED_BULLET_RE.match(text):
                kind, text = "li", _TYPED_BULLET_RE.sub("", text)
            if kind == "li":
                list_buf.append(text)
            else:
                flush_list()
                current["paragraphs"].append(text)
    flush_list()
    # Unnumbered headings after the last numbered section are left out: they
    # are page furniture (a footer "Contact us" block), not policy. Their text
    # went to them, so it doesn't leak into the last real section either.

    ids = {s["id"] for s in sections}
    for s in sections:
        if s["parent"] and s["parent"] not in ids:
            s["parent"] = None

    contact = None
    for s in reversed(sections):
        if "contact" in s["title"].lower():
            found = _EMAIL_RE.search("\n".join(s["paragraphs"]))
            if found:
                contact = found.group(0).rstrip(".")
                break
    if contact is None:
        found = _EMAIL_RE.search(full_text)
        contact = found.group(0).rstrip(".") if found else None

    updated = _UPDATED_RE.search(full_text)
    return {
        "title": title or default_title or "MiraQ Shopper Privacy Policy",
        "url": url,
        "last_updated": updated.group(1).strip() if updated else None,
        "contact_email": contact,
        "sections": sections,
    }


def _build_plain(blocks, full_text: str, url: str, default_title: Optional[str]) -> dict:
    title: Optional[str] = None
    sections: List[dict] = []
    seen: dict = {}
    current = {"id": "intro", "number": None, "title": "", "heading": "", "anchor": None,
               "parent": None, "paragraphs": []}
    list_buf: List[str] = []

    def flush_list():
        nonlocal list_buf
        if list_buf:
            current["paragraphs"].append("\n".join(f"- {x}" for x in list_buf))
        list_buf = []

    def close():
        flush_list()
        if current["paragraphs"]:
            sections.append(current)

    for kind, text, anchor in blocks:
        if kind == "t":
            title = title or text
            continue
        if kind == "h":
            close()
            base = _slug(text) or "section"
            seen[base] = seen.get(base, 0) + 1
            sid = base if seen[base] == 1 else f"{base}-{seen[base]}"
            current = {"id": sid, "number": None, "title": text.rstrip(":"), "heading": text,
                       "anchor": anchor, "parent": None, "paragraphs": []}
            continue
        if kind == "p" and _TYPED_BULLET_RE.match(text):
            kind, text = "li", _TYPED_BULLET_RE.sub("", text)
        if kind == "li":
            list_buf.append(text)
        else:
            flush_list()
            current["paragraphs"].append(text)
    close()

    name = title or default_title or "Document"
    for s in sections:
        if s["id"] == "intro":
            s["title"] = s["heading"] = name     # untitled opening: named after the document
    found = _EMAIL_RE.search(full_text)
    updated = _UPDATED_RE.search(full_text)
    return {
        "title": name,
        "url": url,
        "last_updated": updated.group(1).strip() if updated else None,
        "contact_email": found.group(0).rstrip(".") if found else None,
        "sections": sections,
    }


def check(policy: dict) -> List[str]:
    """What looks wrong with a parsed document (empty list = usable)."""
    problems = []
    if not policy["sections"]:
        problems.append("no text found — is this the right file/format?")
    for s in policy["sections"]:
        if not s["paragraphs"] and not any(c["parent"] == s["id"] for c in policy["sections"]):
            problems.append(f"section {s['id']} ({s['title']!r}) has no text")
    return problems


def summary(policy: dict) -> str:
    out = [f"title:         {policy['title']}",
           f"url:           {policy['url']}",
           f"last_updated:  {policy['last_updated']}",
           f"contact_email: {policy['contact_email']}",
           f"sections:      {len(policy['sections'])}", ""]
    for s in policy["sections"]:
        words = sum(len(p.split()) for p in s["paragraphs"])
        first = s["paragraphs"][0][:70] + "…" if s["paragraphs"] else "(no text)"
        out.append(f"  {s['id']:<44} {len(s['paragraphs']):>2} paras {words:>4} words | {s['title']}")
        last = s["paragraphs"][-1][-70:] if s["paragraphs"] else ""
        out.append(f"  {'':<44} first: {first}")
        if len(s["paragraphs"]) > 1:
            out.append(f"  {'':<44} last:  …{last}")
    return "\n".join(out)


# ── Word (.docx) ─────────────────────────────────────────────────────────────

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _attr(el, name: str) -> Optional[str]:
    return None if el is None else el.get(_W + name)


def _num_state(ppr) -> Optional[bool]:
    """True = numbered, False = numbering switched off (numId 0), None = not said."""
    if ppr is None:
        return None
    num = ppr.find(_W + "numPr")
    if num is None:
        return None
    return _attr(num.find(_W + "numId"), "val") not in (None, "0")


def _docx_styles(zf: zipfile.ZipFile) -> Tuple[Dict[str, int], set]:
    """(styleId -> heading level, styleIds that carry automatic numbering).

    Levels: 0 = Title, 1 = Heading 1, …, read by style *name* and outline
    level, so a Word file made in another UI language (style id "Titre1",
    "Überschrift1") still works. Numbering is often attached to the Heading
    style itself rather than to each paragraph, so it's resolved here,
    following "based on" up a few steps.
    """
    levels: Dict[str, int] = {}
    own_num: Dict[str, Optional[bool]] = {}
    based_on: Dict[str, str] = {}
    try:
        root = ET.fromstring(zf.read("word/styles.xml"))
    except (KeyError, ET.ParseError):
        return levels, set()
    for st in root.iter(_W + "style"):
        if _attr(st, "type") != "paragraph":
            continue
        sid = _attr(st, "styleId")
        name = (_attr(st.find(_W + "name"), "val") or "").strip().lower()
        ppr = st.find(_W + "pPr")
        outline = _attr(ppr.find(_W + "outlineLvl"), "val") if ppr is not None else None
        m = re.match(r"heading\s*(\d)$", name)
        if m:
            levels[sid] = int(m.group(1))
        elif name == "title":
            levels[sid] = 0
        elif outline is not None and outline.isdigit() and int(outline) < 9:
            levels[sid] = int(outline) + 1
        own_num[sid] = _num_state(ppr)
        parent = _attr(st.find(_W + "basedOn"), "val")
        if parent:
            based_on[sid] = parent

    numbered = set()
    for sid in own_num:
        cur, state = sid, None
        for _ in range(6):
            state = own_num.get(cur)
            if state is not None or cur not in based_on:
                break
            cur = based_on[cur]
        if state:
            numbered.add(sid)
    return levels, numbered


def _docx_text(el) -> str:
    parts: List[str] = []
    for node in el.iter():
        tag = node.tag
        if tag == _W + "t":
            parts.append(node.text or "")
        elif tag == _W + "tab":
            parts.append(" ")
        elif tag in (_W + "br", _W + "cr"):
            parts.append("\n")
    return _clean("".join(parts))


def _docx_body_items(el):
    """Paragraphs and tables in reading order, looking inside content controls."""
    for child in el:
        if child.tag in (_W + "p", _W + "tbl"):
            yield child
        elif child.tag in (_W + "sdt", _W + "sdtContent", _W + "customXml"):
            yield from _docx_body_items(child)


def blocks_from_docx(path: str) -> Tuple[List[Tuple[str, str, Optional[str]]], str]:
    with zipfile.ZipFile(path) as zf:
        levels, numbered_styles = _docx_styles(zf)
        root = ET.fromstring(zf.read("word/document.xml"))
    body = root.find(_W + "body")
    if body is None:
        return [], ""

    blocks: List[Tuple[str, str, Optional[str]]] = []
    counters: List[int] = []          # auto-numbering, one counter per heading level

    for item in _docx_body_items(body):
        if item.tag == _W + "tbl":
            for tr in item.iter(_W + "tr"):
                cells = [_docx_text(tc) for tc in tr.findall(_W + "tc")]
                row = " – ".join(c for c in cells if c)
                if row:
                    blocks.append(("li", row, None))
            continue

        text = _docx_text(item)
        if not text:
            continue
        ppr = item.find(_W + "pPr")
        style = _attr(ppr.find(_W + "pStyle"), "val") if ppr is not None else None
        level = levels.get(style) if style else None
        if level is None and ppr is not None:
            ol = _attr(ppr.find(_W + "outlineLvl"), "val")
            if ol is not None and ol.isdigit() and int(ol) < 9:
                level = int(ol) + 1
        para_num = _num_state(ppr)
        auto_numbered = para_num if para_num is not None else (style in numbered_styles)

        if level is None:
            blocks.append(("li" if auto_numbered else "p", text, None))
            continue
        if level == 0:
            blocks.append(("t", text, None))      # Title: the document's name, never a section
            continue

        typed = _NUMBERED_RE.match(text)
        if typed:
            # keep the auto-numbering counters in step with typed numbers
            counters = [int(x) for x in typed.group(1).split(".")]
        elif auto_numbered:
            while len(counters) < level:
                counters.append(0)
            counters = counters[:level]
            counters[level - 1] += 1
            number = ".".join(str(c or 1) for c in counters)
            text = f"{number}. {text}" if level == 1 else f"{number} {text}"
        blocks.append(("h", text, None))

    return blocks, "\n".join(t for _, t, _ in blocks)


# ── one entry point ──────────────────────────────────────────────────────────

def load_source(path: str, public_url: str, default_title: Optional[str] = None) -> dict:
    """Read a policy file (format by extension) into the JSON shape. Not checked."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        blocks, full = blocks_from_docx(path)
    elif ext in (".html", ".htm"):
        with open(path, encoding="utf-8") as f:
            blocks, full = blocks_from_html(f.read())
    elif ext in (".txt", ".md", ".text"):
        with open(path, encoding="utf-8") as f:
            blocks, full = blocks_from_text(f.read())
    else:
        raise ValueError(f"unsupported policy file type {ext!r} (use .docx, .html or .txt)")
    return build_policy(blocks, full, public_url, default_title)
