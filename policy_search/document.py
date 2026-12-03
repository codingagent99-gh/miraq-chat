"""
policy_search/document.py — the backend's copy of the MiraQ Shopper privacy
policy, loaded once per process.

The copy is policy_search/privacy_policy.json. It is built from the policy's
Word file, whose location is set in the backend .env:

    POLICY_SOURCE_FILE=/full/path/to/miraq_privacy_policy.docx

On first use in a process:
  * JSON already there      -> use it as it is; it is never rebuilt or overwritten
  * JSON missing            -> build it from POLICY_SOURCE_FILE, save it, use it
So after editing the Word file: delete the JSON and restart the app.
(import_policy.py does the same build by hand, with a preview.)

One document for every store: the policy is MiraQ's, not the merchant's.

    {
      "title": "MiraQ Shopper Privacy Policy",
      "url": "https://silfratech.com/miraq-shopper-privacy-policy/",
      "last_updated": "26 October 2026",
      "contact_email": "...",
      "sections": [
        {"id": "6", "number": "6", "title": "Data Retention and Deletion",
         "heading": "6. Data Retention and Deletion", "anchor": null,
         "parent": null, "paragraphs": ["...", "..."]},
        ...
      ]
    }

Fail-safe: no usable copy — the JSON is invalid, or it is missing and the
Word file is unset, missing or doesn't read as a numbered policy — switches
the feature off (get_policy() returns None, logged once with the reason).
Policy questions then go down the normal chat path exactly as before this
feature existed: never a crash, never a half-read document quoting the wrong
text. An invalid JSON is NOT rebuilt automatically; delete it to rebuild.

Other settings: POLICY_DOC_PATH puts the JSON somewhere else (tests,
staging); POLICY_PUBLIC_URL changes the page shoppers are linked to.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import quote

from chat_logger import get_logger

logger = get_logger("miraq_chat")

DEFAULT_POLICY_URL = "https://silfratech.com/miraq-shopper-privacy-policy/"
_DEFAULT_PATH = os.path.join(os.path.dirname(__file__), "privacy_policy.json")


@dataclass(frozen=True)
class Section:
    id: str
    number: Optional[str]
    title: str
    heading: str
    paragraphs: List[str]
    parent: Optional[str] = None
    anchor: Optional[str] = None


@dataclass(frozen=True)
class PolicyDoc:
    title: str
    url: str
    last_updated: Optional[str]
    contact_email: Optional[str]
    sections: List[Section] = field(default_factory=list)

    def section(self, section_id: str) -> Optional[Section]:
        for s in self.sections:
            if s.id == section_id:
                return s
        return None

    def children(self, section_id: str) -> List[Section]:
        return [s for s in self.sections if s.parent == section_id]

    def link_to(self, section: Optional[Section]) -> str:
        """Deep link to a section.

        An id on the heading (once the site adds them) gives a normal #anchor.
        Until then a text fragment (#:~:text=) scrolls to the heading in
        Chrome, Edge and Safari; other browsers just open the top of the page.
        """
        if not self.url:
            return ""
        if section is None:
            return self.url
        base = self.url.split("#", 1)[0]
        if section.anchor:
            return f"{base}#{section.anchor}"
        # "-", "&" and "," have a meaning inside a text fragment; quote()
        # leaves "-" alone, so encode it by hand ("Third-Party" -> Third%2DParty).
        return f"{base}#:~:text={quote(section.heading, safe='').replace('-', '%2D')}"


class PolicyDocError(ValueError):
    pass


def parse_policy(raw: dict) -> PolicyDoc:
    """Validate a loaded JSON dict. Raises PolicyDocError on anything off."""
    if not isinstance(raw, dict):
        raise PolicyDocError("top level is not an object")
    url = str(raw.get("url") or "").strip()
    if url and not url.startswith("https://"):
        raise PolicyDocError("url is not https")      # empty = no public page (quoted without a link)

    sections: List[Section] = []
    seen = set()
    for i, s in enumerate(raw.get("sections") or []):
        if not isinstance(s, dict):
            raise PolicyDocError(f"section {i} is not an object")
        sid = str(s.get("id") or "").strip()
        title = str(s.get("title") or "").strip()
        if not sid or not title:
            raise PolicyDocError(f"section {i} has no id or title")
        if sid in seen:
            raise PolicyDocError(f"duplicate section id {sid!r}")
        seen.add(sid)
        paras = [str(p).strip() for p in (s.get("paragraphs") or []) if str(p).strip()]
        sections.append(Section(
            id=sid,
            number=(str(s["number"]).strip() if s.get("number") else None),
            title=title,
            heading=str(s.get("heading") or title).strip(),
            paragraphs=paras,
            parent=(str(s["parent"]).strip() if s.get("parent") else None),
            anchor=(str(s["anchor"]).strip() if s.get("anchor") else None),
        ))

    if not sections:
        raise PolicyDocError("no sections")
    if not any(s.paragraphs for s in sections):
        raise PolicyDocError("no section has any text")
    for s in sections:
        if s.parent and s.parent not in seen:
            raise PolicyDocError(f"section {s.id!r} has unknown parent {s.parent!r}")

    return PolicyDoc(
        title=str(raw.get("title") or "Privacy Policy").strip(),
        url=url,
        last_updated=(str(raw["last_updated"]).strip() if raw.get("last_updated") else None),
        contact_email=(str(raw["contact_email"]).strip() if raw.get("contact_email") else None),
        sections=sections,
    )


_lock = threading.Lock()
_loaded = False
_doc: Optional[PolicyDoc] = None


def json_path() -> str:
    return os.getenv("POLICY_DOC_PATH") or _DEFAULT_PATH


def public_url() -> str:
    return os.getenv("POLICY_PUBLIC_URL") or DEFAULT_POLICY_URL


def _write_new(path: str, payload: dict) -> bool:
    """Create `path` only if it doesn't exist yet. Atomic: other workers
    starting at the same moment never see a half-written file. False if
    another worker created it first (its copy is then the one to use)."""
    folder = os.path.dirname(path) or "."
    tmp = os.path.join(folder, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.link(tmp, path)            # fails if path exists: never overwrites
        return True
    except FileExistsError:
        return False
    except OSError:
        if os.path.exists(path):
            return False
        os.replace(tmp, path)         # filesystem without hard links
        return True
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _build_from_source(path: str) -> Optional[PolicyDoc]:
    """JSON is missing: build it from POLICY_SOURCE_FILE. None = feature off."""
    source = (os.getenv("POLICY_SOURCE_FILE") or "").strip()
    if not source:
        logger.error(f"PolicySearch: OFF — {path} doesn't exist and POLICY_SOURCE_FILE "
                     f"is not set in .env, so there's nothing to build it from")
        return None
    if not os.path.isfile(source):
        logger.error(f"PolicySearch: OFF — POLICY_SOURCE_FILE not found: {source}")
        return None

    from policy_search.source import check, load_source   # only needed on a build
    try:
        payload = load_source(source, public_url())
    except Exception as e:  # corrupt .docx, bad zip, unreadable file…
        logger.error(f"PolicySearch: OFF — couldn't read {source}: {e}")
        return None
    problems = check(payload)
    if problems:
        logger.error(f"PolicySearch: OFF — {source} doesn't look like the policy: "
                     + "; ".join(problems))
        return None
    doc = parse_policy(payload)

    try:
        if _write_new(path, payload):
            logger.info(f"PolicySearch: built {path} from {source} "
                        f"({len(doc.sections)} sections)")
        else:
            # another worker won the race; use what it wrote so all agree
            with open(path, encoding="utf-8") as f:
                doc = parse_policy(json.load(f))
    except OSError as e:
        logger.warning(f"PolicySearch: built from {source} but couldn't save {path} ({e}); "
                       f"using it from memory — it will be rebuilt on every restart")
    return doc


def get_policy() -> Optional[PolicyDoc]:
    """The policy copy, or None when there's no usable one (feature off)."""
    global _loaded, _doc
    if _loaded:
        return _doc
    with _lock:
        if _loaded:
            return _doc
        path = json_path()
        if not os.path.exists(path):
            _doc = _build_from_source(path)
        else:
            try:
                with open(path, encoding="utf-8") as f:
                    _doc = parse_policy(json.load(f))
                logger.info(
                    f"PolicySearch: loaded {len(_doc.sections)} sections "
                    f"(last_updated={_doc.last_updated!r}) from {path}"
                )
            except (OSError, ValueError) as e:  # JSONDecodeError and PolicyDocError are ValueErrors
                _doc = None
                logger.error(f"PolicySearch: OFF — invalid policy copy at {path}: {e}. "
                             f"Delete it and restart to rebuild it from POLICY_SOURCE_FILE")
        _loaded = True
        return _doc


def reset_cache() -> None:
    """Forget the loaded copy (tests; or after re-importing without a restart)."""
    global _loaded, _doc
    with _lock:
        _loaded = False
        _doc = None
