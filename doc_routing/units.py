"""
doc_routing/units.py — the passages a shopper's question can be answered from.

A Unit is one quotable piece: a section of a document, or one FAQ question
with its answer. Built from
  * our own documents (miraq_docs) — every store sees these
  * the store's own documents (store_documents rows in that store's database:
    the Store Info pages, later .docx uploads) — only that store sees these
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import quote


@dataclass(frozen=True)
class Unit:
    key: str                    # stable id: "miraq:<doc>:<section>" / "store:<kind>:s3" / "store:<kind>:q2"
    source: str                 # "miraq" | "store"
    doc_title: str              # "MiraQ privacy policy", "Refund and Returns Policy"…
    heading: str                # shown in bold above the quote
    title: str                  # what the passage is about (section title / FAQ question)
    paragraphs: List[str] = field(default_factory=list)
    link: Optional[str] = None  # where "read more" goes (None = quote without a link)
    page_url: Optional[str] = None
    is_faq: bool = False


def _fragment_link(url: str, heading: str) -> str:
    """Link that scrolls to `heading` (text fragment; '-' must be encoded by hand)."""
    if not url or not heading or len(heading) > 100:
        return url or None
    return f"{url.split('#', 1)[0]}#:~:text={quote(heading, safe='').replace('-', '%2D')}"


def miraq_units(miraq_docs) -> List[Unit]:
    out: List[Unit] = []
    for md in miraq_docs:
        doc = md.doc
        for s in doc.sections:
            if not s.paragraphs:
                continue
            from_page = s.id != "intro"
            link = (doc.link_to(s) if from_page else doc.url) or None
            out.append(Unit(key=f"miraq:{md.key}:{s.id}", source="miraq", doc_title=md.title,
                            heading=s.heading, title=s.title, paragraphs=list(s.paragraphs),
                            link=link, page_url=doc.url or None))
    return out


def store_units(rows: List[dict]) -> List[Unit]:
    out: List[Unit] = []
    for d in rows:
        kind = d.get("kind") or "doc"
        title = d.get("title") or kind
        url = d.get("url") or ""
        for i, s in enumerate(d.get("sections") or []):
            paras = [p for p in (s.get("paragraphs") or []) if p]
            if not paras:
                continue
            heading = s.get("heading") or ""
            out.append(Unit(key=f"store:{kind}:s{i}", source="store", doc_title=title,
                            heading=heading or title, title=s.get("title") or title,
                            paragraphs=paras, link=_fragment_link(url, heading) if heading else (url or None),
                            page_url=url or None))
        for i, q in enumerate(d.get("faq") or []):
            answer = [p for p in (q.get("answer") or []) if p]
            question = (q.get("question") or "").strip()
            if not answer or not question:
                continue
            out.append(Unit(key=f"store:{kind}:q{i}", source="store", doc_title=title,
                            heading=question, title=question, paragraphs=answer,
                            link=_fragment_link(url, question), page_url=url or None, is_faq=True))
    return out
