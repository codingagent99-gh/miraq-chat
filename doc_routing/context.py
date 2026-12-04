"""
doc_routing/context.py — each store's ready-to-use indexes and calibration,
built in the background and cached per worker.

Embedding a store's documents and catalog takes a few seconds, so it never
happens on a shopper's request: the first message after a change starts a
background build and routing stands aside (returns None) until it's ready.

Rebuilt when:
  documents   the store's store_documents rows change (storage.signature) or
              our own documents are reloaded (restart)
  catalog     the StoreLoader reloads (its _last_loaded time changes)
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional

from chat_logger import get_logger
from doc_routing.calibrate import Calibration, calibrate
from doc_routing.index import CatalogIndex, DocIndex
from doc_routing.miraq_docs import load_miraq_docs
from doc_routing.units import miraq_units, store_units

logger = get_logger("miraq_chat")


@dataclass
class StoreContext:
    docs: Optional[DocIndex] = None
    catalog: Optional[CatalogIndex] = None
    calibration: Optional[Calibration] = None
    doc_key: Optional[tuple] = None
    catalog_key: Optional[float] = None
    building: bool = False
    retry_at: float = 0.0       # after a failed build, wait before trying again

    @property
    def ready(self) -> bool:
        return self.docs is not None and self.catalog is not None and self.calibration is not None


_contexts: Dict[str, StoreContext] = {}
_lock = threading.Lock()


_RETRY_AFTER_FAILED_BUILD_S = 120.0


def get_context(tenant, store_loader) -> Optional[StoreContext]:
    """The store's context if ready, else None (and a build is started if needed)."""
    from store_docs.storage import load_documents, signature
    from store_docs.uploads import load_upload_documents, upload_signature
    key = getattr(tenant, "db_name", None) or getattr(tenant, "license_id", None)
    if not key or store_loader is None:
        return None
    if getattr(tenant, "db_name", None):
        # Store Info pages + uploaded Word documents: a change to either rebuilds.
        page_sig, upload_sig = signature(tenant), upload_signature(tenant)
        sig = None if page_sig is None and upload_sig is None else (page_sig or ()) + (upload_sig or ())
    else:
        sig = ()
    doc_key = (sig,)
    catalog_key = getattr(store_loader, "_last_loaded", None)

    with _lock:
        ctx = _contexts.setdefault(key, StoreContext())
        stale = ctx.doc_key != doc_key or ctx.catalog_key != catalog_key
        if stale and not ctx.building and time.time() >= ctx.retry_at:
            ctx.building = True
            rows = (load_documents(tenant) + load_upload_documents(tenant)) if sig else []
            threading.Thread(target=_build, args=(key, rows, doc_key, store_loader, catalog_key),
                             daemon=True, name=f"docroute-build-{key}").start()
        return ctx if (ctx.ready and not stale) else None


def _build(key, rows, doc_key, store_loader, catalog_key) -> None:
    try:
        ctx = _contexts[key]
        units = miraq_units(load_miraq_docs()) + store_units(rows)
        docs = ctx.docs if ctx.doc_key == doc_key and ctx.docs is not None else DocIndex.build(units)
        catalog = (ctx.catalog if ctx.catalog_key == catalog_key and ctx.catalog is not None
                   else CatalogIndex.build(store_loader))
        cal = calibrate(docs, catalog) if docs is not None and catalog is not None else None
        with _lock:
            ctx.docs, ctx.catalog, ctx.calibration = docs, catalog, cal
            if docs is not None and catalog is not None:
                ctx.doc_key, ctx.catalog_key = doc_key, catalog_key
            else:
                ctx.retry_at = time.time() + _RETRY_AFTER_FAILED_BUILD_S
        if cal is None:
            logger.warning(f"DocRoute: not ready for {key} | passages={len(units)} "
                           f"docs_index={'ok' if docs else 'none'} catalog_index={'ok' if catalog else 'none'}"
                           f" (embedding service down, or too little data to calibrate)")
        else:
            logger.info(f"DocRoute: ready for {key} | passages={len(units)} catalog={len(catalog.phrases)} | "
                        f"threshold={cal.threshold:.3f} band={cal.band:.3f} floor={cal.floor:.3f} "
                        f"separation={cal.accuracy:.0%} (doc examples {cal.n_doc}, shop examples {cal.n_shop})")
    except Exception as e:
        logger.error(f"DocRoute: build failed for {key} | {type(e).__name__}: {e}", exc_info=True)
        with _lock:
            if key in _contexts:
                _contexts[key].retry_at = time.time() + _RETRY_AFTER_FAILED_BUILD_S
    finally:
        with _lock:
            if key in _contexts:
                _contexts[key].building = False


def reset_for_tests() -> None:
    with _lock:
        _contexts.clear()
