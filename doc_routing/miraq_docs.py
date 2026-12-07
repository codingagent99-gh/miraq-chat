"""
doc_routing/miraq_docs.py — our own documents (privacy policy, terms…), shared
by every store.

Every .docx in MIRAQ_DOCS_DIR becomes one document. Its parsed copy is kept in
policy_search/built/<file name>.json and follows the same rule as the privacy
policy copy: built once when missing, never rebuilt or overwritten. After
editing a Word file: delete its .json and restart.

Optional MIRAQ_DOCS_DIR/docs.json gives a title, a public link and the names
a shopper uses for us, per file:
    {"privacy_policy.docx": {"title": "MiraQ privacy policy",
                             "url": "https://silfratech.com/miraq-shopper-privacy-policy/",
                             "asked_as": ["MiraQ"]}}
Without a link, answers quote the document without a "read more" link.

Our documents answer only when the shopper asks about us — the message names
one of the document's "asked_as" names (default: MiraQ), as a whole word, in
any letter case. Otherwise the store's own documents answer: a store's
privacy policy is the store's to give, ours only covers the chat assistant.

The privacy policy set up earlier (POLICY_SOURCE_FILE) is still picked up, so
nothing has to move; if the same document is also in the folder it is used once.

A file that can't be read is skipped (logged); the others still load.
"""

from __future__ import annotations

import glob
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from chat_logger import get_logger
from doc_routing import config
from policy_search.document import PolicyDoc, _write_new, get_policy, parse_policy

logger = get_logger("miraq_chat")


DEFAULT_ASKED_AS: Tuple[str, ...] = ("MiraQ",)


@dataclass(frozen=True)
class MiraqDoc:
    key: str            # file stem, e.g. "privacy_policy"
    title: str
    doc: PolicyDoc
    asked_as: Tuple[str, ...] = DEFAULT_ASKED_AS   # names that mean "asking about us"


_lock = threading.Lock()
_cache: Optional[List[MiraqDoc]] = None


def _pretty(stem: str) -> str:
    return stem.replace("_", " ").replace("-", " ").strip().capitalize() or "Document"


def _load_meta(folder: str) -> dict:
    path = os.path.join(folder, "docs.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        logger.warning(f"MiraqDocs: ignoring unreadable {path}: {e}")
        return {}


def _load_one(path: str, meta: dict) -> Optional[MiraqDoc]:
    from policy_search.source import check, load_source
    name = os.path.basename(path)
    stem = os.path.splitext(name)[0]
    info = meta.get(name) if isinstance(meta.get(name), dict) else {}
    url = str(info.get("url") or "").strip()
    title = str(info.get("title") or "").strip() or None
    built = os.path.join(config.BUILT_DIR, f"{stem}.json")
    try:
        if os.path.exists(built):
            with open(built, encoding="utf-8") as f:
                doc = parse_policy(json.load(f))
        else:
            payload = load_source(path, url, default_title=title or _pretty(stem))
            problems = check(payload)
            if problems:
                logger.error(f"MiraqDocs: skipped {name}: " + "; ".join(problems))
                return None
            os.makedirs(config.BUILT_DIR, exist_ok=True)
            _write_new(built, payload)
            doc = parse_policy(payload)
            logger.info(f"MiraqDocs: built {built} from {name} ({len(doc.sections)} sections)")
    except Exception as e:
        logger.error(f"MiraqDocs: skipped {name}: {type(e).__name__}: {e}. "
                     f"If its .json is broken, delete it and restart.")
        return None
    names = info.get("asked_as")
    asked_as = tuple(str(n).strip() for n in names if str(n).strip()) if isinstance(names, list) else ()
    return MiraqDoc(key=stem, title=title or doc.title, doc=doc, asked_as=asked_as or DEFAULT_ASKED_AS)


def load_miraq_docs() -> List[MiraqDoc]:
    """All of our documents (cached for the life of the process)."""
    global _cache
    if _cache is not None:
        return _cache
    with _lock:
        if _cache is not None:
            return _cache
        docs: List[MiraqDoc] = []
        folder = config.MIRAQ_DOCS_DIR
        if folder and os.path.isdir(folder):
            meta = _load_meta(folder)
            for path in sorted(glob.glob(os.path.join(folder, "*.docx"))):
                if os.path.basename(path).startswith("~$"):
                    continue                      # Word's lock file while a document is open
                d = _load_one(path, meta)
                if d is not None:
                    docs.append(d)
        elif folder:
            logger.error(f"MiraqDocs: MIRAQ_DOCS_DIR is not a folder: {folder}")

        legacy = get_policy()                     # POLICY_SOURCE_FILE / privacy_policy.json
        if legacy is not None and not any(d.doc.title == legacy.title for d in docs):
            docs.append(MiraqDoc(key="privacy_policy", title=legacy.title, doc=legacy))
        _cache = docs
        logger.info(f"MiraqDocs: {len(docs)} document(s): {[d.title for d in docs]}")
        return docs


def asks_about(message: str, names) -> bool:
    """True if the message names us: one of `names` as a whole word or phrase."""
    text = (message or "").lower()
    return any(re.search(r"(?<!\w)" + re.escape(n.lower()) + r"(?!\w)", text) for n in names if n)


def names_by_key() -> Dict[str, Tuple[str, ...]]:
    return {d.key: d.asked_as for d in load_miraq_docs()}


def reset_cache() -> None:
    global _cache
    with _lock:
        _cache = None
