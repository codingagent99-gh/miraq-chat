"""
store_docs/uploads.py — Word (.docx) documents a store uploads on the plugin's
Store Info tab (warranty terms, care guide, installation notes…), next to the
Shipping / Returns / FAQ page picker.

The plugin sends the file straight here (routes/webhook_routes.py, signed with
the site key); it is never put in the WordPress media library. The file is
checked, parsed with the same Word reader as our own documents
(policy_search/source.py) and only the parsed text is kept, in the store's own
database (models/store_upload.py). The chat searches it with the Store Info
pages (doc_routing/context.py) and answers by quoting; there is no web page,
so answers have no "read more" link.

Limits (from .env, all plans):
    STORE_DOCS_MAX_FILES      documents per store            (default 10)
    STORE_DOCS_MAX_TOTAL_MB   uploaded file sizes, together  (default 5)
Uploading a file with the same name as one already there replaces it.

Every function goes through the store's own engine, never db.session (same as
store_docs/storage.py). The table is created on first use for stores
provisioned before it existed; new stores get it at provisioning.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from sqlalchemy import delete, func, select

from chat_logger import get_logger

logger = get_logger("miraq_chat")

MAX_FILES = int(os.getenv("STORE_DOCS_MAX_FILES", "10"))
MAX_TOTAL_BYTES = int(float(os.getenv("STORE_DOCS_MAX_TOTAL_MB", "5")) * 1024 * 1024)

# Guards on what a .docx may unpack to (a small zip can expand enormously).
_MAX_ZIP_ENTRIES = 2000
_MAX_UNPACKED_BYTES = 60 * 1024 * 1024
_MAX_XML_BYTES = 25 * 1024 * 1024        # word/document.xml, word/styles.xml
# What one document may hold once parsed (every passage is embedded).
_MAX_SECTIONS = 300
_MAX_CHARS = 300_000
_MAX_FILENAME = 120
_MAX_TITLE = 120

_ensured: set = set()
_ensure_lock = threading.Lock()


class UploadError(ValueError):
    """A problem the store admin can fix; the message is shown in the plugin."""


# ── storage plumbing ─────────────────────────────────────────────────────────

def _engine(tenant):
    from store_registry import get_engine_registry
    registry = get_engine_registry()
    if registry is None or not getattr(tenant, "db_name", None):
        return None
    return registry.get_engine(tenant.db_name)


def _table():
    from models.store_upload import StoreUpload
    return StoreUpload.__table__


def ensure_table(tenant) -> bool:
    if not tenant or not getattr(tenant, "db_name", None):
        return False
    if tenant.db_name in _ensured:
        return True
    engine = _engine(tenant)
    if engine is None:
        return False
    from models import db
    with _ensure_lock:
        if tenant.db_name not in _ensured:
            db.metadata.create_all(bind=engine, tables=[_table()], checkfirst=True)
            _ensured.add(tenant.db_name)
    return True


def _meta(row) -> dict:
    m = row._mapping
    return {
        "id": m["id"],
        "filename": m["filename"],
        "title": m["title"],
        "size_bytes": int(m["size_bytes"] or 0),
        "sections": len(m["sections"] or []) if "sections" in m else None,
        "uploaded_at": m["uploaded_at"].isoformat() if m["uploaded_at"] else None,
    }


def limits() -> dict:
    return {"max_files": MAX_FILES, "max_total_bytes": MAX_TOTAL_BYTES}


# ── reading ──────────────────────────────────────────────────────────────────

def list_uploads(tenant) -> List[dict]:
    """The store's uploads for the plugin's list (no text), oldest first."""
    if not ensure_table(tenant):
        raise RuntimeError("store database unavailable")
    t = _table()
    with _engine(tenant).connect() as conn:
        rows = conn.execute(select(t).order_by(t.c.uploaded_at)).all()
    return [_meta(r) for r in rows]


def load_upload_documents(tenant) -> List[dict]:
    """The uploads in the shape doc_routing.units.store_units() reads ([] if
    none / unavailable). No url: answers quote without a link."""
    try:
        if not ensure_table(tenant):
            return []
        t = _table()
        with _engine(tenant).connect() as conn:
            rows = conn.execute(select(t.c.id, t.c.title, t.c.sections).order_by(t.c.uploaded_at)).all()
        return [{"kind": f"upload-{r.id[:12]}", "title": r.title, "url": "",
                 "sections": r.sections or [], "faq": []} for r in rows]
    except Exception as e:
        logger.warning(f"store_docs: could not read uploads | db={getattr(tenant, 'db_name', None)} | {e}")
        return []


def upload_signature(tenant) -> Optional[Tuple]:
    """Cheap fingerprint of the uploads, for cache checks. None on error."""
    try:
        if not ensure_table(tenant):
            return None
        t = _table()
        with _engine(tenant).connect() as conn:
            rows = conn.execute(select(t.c.id, t.c.uploaded_at).order_by(t.c.id)).all()
        return tuple(("upload", i, u.isoformat() if u else "") for i, u in rows)
    except Exception as e:
        logger.warning(f"store_docs: could not read upload signature | db={getattr(tenant, 'db_name', None)} | {e}")
        return None


# ── checking and parsing a file ──────────────────────────────────────────────

def clean_filename(name: str) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)[:_MAX_FILENAME]
    if not base.lower().endswith(".docx"):
        raise UploadError("Only Word documents (.docx) can be uploaded.")
    if len(base) <= len(".docx"):
        raise UploadError("The file needs a name.")
    return base


def _pretty_title(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    stem = re.sub(r"[_\-]+", " ", stem).strip()
    return (stem[:1].upper() + stem[1:])[:_MAX_TITLE] if stem else "Document"


def check_docx(data: bytes) -> None:
    """Raise UploadError unless `data` is a sane, unencrypted .docx."""
    if not data:
        raise UploadError("The file is empty.")
    if data[:4] == b"\xd0\xcf\x11\xe0":
        # OLE container: an old .doc, or a password-protected .docx.
        raise UploadError("This file is password-protected or in the old Word format (.doc). "
                          "Save it as a normal .docx without a password and upload it again.")
    if data[:4] != b"PK\x03\x04":
        raise UploadError("This isn't a Word document (.docx).")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            names = {i.filename for i in infos}
            if "word/document.xml" not in names:
                raise UploadError("This isn't a Word document (.docx).")
            if len(infos) > _MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > _MAX_UNPACKED_BYTES:
                raise UploadError("This document is too large to read. Remove images or split it, "
                                  "then upload it again.")
            for name in ("word/document.xml", "word/styles.xml"):
                if name not in names:
                    continue
                if zf.getinfo(name).file_size > _MAX_XML_BYTES:
                    raise UploadError("This document is too large to read. Split it into smaller "
                                      "documents and upload them separately.")
                # Word never writes a DOCTYPE; refusing one rules out entity tricks.
                with zf.open(name) as f:
                    head = f.read(4096)
                if b"<!DOCTYPE" in head.upper():
                    raise UploadError("This document can't be read. Save it again from Word as .docx.")
    except UploadError:
        raise
    except (zipfile.BadZipFile, KeyError, OSError, RuntimeError, NotImplementedError):
        raise UploadError("This document can't be read. Save it again from Word as .docx.")


def parse_docx(data: bytes, filename: str) -> Tuple[str, List[dict]]:
    """(title, sections) from a checked .docx. Raises UploadError."""
    from policy_search.source import load_source
    try:
        with tempfile.TemporaryDirectory(prefix="miraq-upload-") as tmp:
            path = os.path.join(tmp, "upload.docx")
            with open(path, "wb") as f:
                f.write(data)
            payload = load_source(path, "", default_title=_pretty_title(filename))
    except UploadError:
        raise
    except Exception as e:
        logger.warning(f"store_docs: upload not readable | file={filename!r} | {type(e).__name__}: {e}")
        raise UploadError("This document can't be read. Save it again from Word as .docx.")

    sections = []
    for s in payload.get("sections") or []:
        paras = [p for p in (s.get("paragraphs") or []) if isinstance(p, str) and p.strip()]
        if not paras:
            continue          # an empty heading is not a reason to refuse the file
        sections.append({"id": s.get("id") or f"s{len(sections)}", "title": s.get("title") or "",
                         "heading": s.get("heading") or "", "paragraphs": paras})
    if not sections:
        raise UploadError("No text was found in this document.")
    if len(sections) > _MAX_SECTIONS or sum(len(p) for s in sections for p in s["paragraphs"]) > _MAX_CHARS:
        raise UploadError("This document is too long. Split it into smaller documents and upload "
                          "them separately.")
    title = str(payload.get("title") or "").strip()[:_MAX_TITLE] or _pretty_title(filename)
    return title, sections


# ── writing ──────────────────────────────────────────────────────────────────

def add_upload(tenant, filename: str, data: bytes, title: str = "") -> dict:
    """Check, parse and save one upload; a file with the same name is replaced.
    Returns the saved row's metadata. Raises UploadError (admin-fixable) or
    RuntimeError (store database unavailable)."""
    filename = clean_filename(filename)
    if len(data) > MAX_TOTAL_BYTES:
        raise UploadError(f"This file is {_mb(len(data))}. Documents can be up to "
                          f"{_mb(MAX_TOTAL_BYTES)} in total.")
    check_docx(data)
    parsed_title, sections = parse_docx(data, filename)
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:_MAX_TITLE] or parsed_title

    if not ensure_table(tenant):
        raise RuntimeError("store database unavailable")
    t = _table()
    digest = hashlib.sha256(data).hexdigest()
    now = datetime.now(timezone.utc)
    new_id = uuid.uuid4().hex
    with _engine(tenant).begin() as conn:
        rows = conn.execute(select(t.c.id, t.c.filename, t.c.size_bytes, t.c.sha256)).all()
        same_name = [r for r in rows if r.filename.lower() == filename.lower()]
        others = [r for r in rows if r.filename.lower() != filename.lower()]
        dup = next((r for r in others if r.sha256 == digest), None)
        if dup is not None:
            raise UploadError(f"This document is already uploaded as {dup.filename}.")
        if len(others) >= MAX_FILES:
            raise UploadError(f"You can upload up to {MAX_FILES} documents. Delete one to add another.")
        used = sum(int(r.size_bytes or 0) for r in others)
        if used + len(data) > MAX_TOTAL_BYTES:
            raise UploadError(f"Not enough space: {_mb(MAX_TOTAL_BYTES - used)} of {_mb(MAX_TOTAL_BYTES)} "
                              f"left and this file is {_mb(len(data))}. Delete a document to make room.")
        for r in same_name:
            conn.execute(delete(t).where(t.c.id == r.id))
        conn.execute(t.insert().values(id=new_id, filename=filename, title=title, size_bytes=len(data),
                                       sha256=digest, sections=sections, uploaded_at=now))
    logger.info(f"store_docs: upload saved | db={tenant.db_name} file={filename!r} "
                f"sections={len(sections)} bytes={len(data)} replaced={len(same_name)}")
    return {"id": new_id, "filename": filename, "title": title, "size_bytes": len(data),
            "sections": len(sections), "uploaded_at": now.isoformat(), "replaced": bool(same_name)}


def delete_upload(tenant, upload_id: str) -> bool:
    """True if it was there."""
    if not ensure_table(tenant):
        raise RuntimeError("store database unavailable")
    t = _table()
    with _engine(tenant).begin() as conn:
        n = conn.execute(delete(t).where(t.c.id == str(upload_id or ""))).rowcount
    if n:
        logger.info(f"store_docs: upload deleted | db={tenant.db_name} id={upload_id}")
    return bool(n)


def usage(tenant) -> dict:
    if not ensure_table(tenant):
        raise RuntimeError("store database unavailable")
    t = _table()
    with _engine(tenant).connect() as conn:
        count, used = conn.execute(select(func.count(), func.coalesce(func.sum(t.c.size_bytes), 0))
                                   .select_from(t)).one()
    return {"files": int(count), "used_bytes": int(used), **limits()}


def _mb(n: int) -> str:
    if n <= 0:
        return "0 KB"
    mb = n / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 0.1 else f"{max(1, round(n / 1024))} KB"