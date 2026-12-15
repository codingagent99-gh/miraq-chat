"""
doc_routing/context.py — each store's ready-to-use indexes and calibration,
built in the background and cached per worker.

Embedding never happens on a shopper's request. A build starts:
  * straight after a change the backend handles itself — a document uploaded
    or deleted, Store Info pages pushed (refresh(), called by those routes);
  * on the next message after any other change (the daily page sweep, a
    catalog reload, a change made through another worker);
  * shortly after start-up, for stores with routing on (warm_up()).

While a store is rebuilding, its previous index keeps answering, so a change
never leaves a gap. The one exception is a deleted document: its passages are
hidden from the old index at once, so it can't be quoted even for the seconds
the rebuild takes. Only a store with no index at all yet (first build since
start-up) stands aside until it's ready — except that the chat waits up to
FIRST_BUILD_WAIT_S for that first build (route.py): each worker builds its
own, and with the embedding cache warm it takes a fraction of a second, so
the first shopper to reach a worker after a restart still gets a document
answer instead of the general fallback (15 Dec 2026).

With utils/embed_cache.py a rebuild only embeds text that is new or changed,
so adding one document takes seconds, not a full re-embed.

Rebuilt when:
  documents   the store's Store Info pages or uploaded documents change
              (storage.signature / uploads.upload_signature), or our own
              documents are reloaded (restart)
  catalog     the StoreLoader reloads (its _last_loaded time changes)
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from typing import Dict, FrozenSet, Optional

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
    store_kinds: FrozenSet[str] = frozenset()   # the store documents this index was built from
    # Unit indices the router must skip: passages of documents deleted since
    # this index was built. Only ever set on the copy handed to a caller.
    hidden_units: FrozenSet[int] = field(default_factory=frozenset)

    @property
    def ready(self) -> bool:
        return self.docs is not None and self.catalog is not None and self.calibration is not None


_contexts: Dict[str, StoreContext] = {}
_lock = threading.Lock()
_built = threading.Condition(_lock)     # notified when a build finishes, ready or not
FIRST_BUILD_WAIT_S = 2.0


_RETRY_AFTER_FAILED_BUILD_S = 120.0
_WARM_MAX = 5                   # stores built after start-up; the rest build on their first message


def _kinds_in(sig) -> FrozenSet[str]:
    """The store document kinds a signature describes: page kinds ("shipping"…)
    and uploads ("upload-<id12>", as store_docs.uploads names them)."""
    kinds = set()
    for part in sig or ():
        if part and part[0] == "upload" and len(part) >= 2:
            kinds.add(f"upload-{str(part[1])[:12]}")
        elif part:
            kinds.add(str(part[0]))
    return frozenset(kinds)


def _hidden(ctx: StoreContext, removed: FrozenSet[str]) -> FrozenSet[int]:
    if not removed or ctx.docs is None:
        return frozenset()
    return frozenset(i for i, u in enumerate(ctx.docs.units)
                     if u.source == "store" and u.key.split(":")[1] in removed)


def get_context(tenant, store_loader, wait_s: float = 0.0) -> Optional[StoreContext]:
    """The store's context, or None if it has never been built yet. Starts a
    background build when the documents or catalog changed; meanwhile the
    previous index is returned (minus any deleted document). With wait_s, a
    store that has no index yet but is building one is waited for, at most
    that long; only a first build is ever waited for, never a rebuild."""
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
        if not ctx.ready and ctx.building and wait_s > 0:
            _built.wait_for(lambda: ctx.ready or not ctx.building, timeout=wait_s)
        if not ctx.ready:
            return None
        if not stale or sig is None:
            return ctx
        removed = ctx.store_kinds - _kinds_in(sig)
        return replace(ctx, hidden_units=_hidden(ctx, removed)) if removed else ctx


def refresh(tenant, store_loader) -> None:
    """Start rebuilding now (in the background) after a change this worker just
    saved — an upload, a delete, a Store Info push — so the next question is
    answered from the new content. No-op if routing is off for the store."""
    try:
        from doc_routing.config import mode_for
        if mode_for(tenant) == "off" or store_loader is None:
            return
        get_context(tenant, store_loader)
    except Exception as e:
        logger.warning(f"DocRoute: refresh failed for {getattr(tenant, 'db_name', None)} | "
                       f"{type(e).__name__}: {e}")


def warm_up(app, registry, delay_s: float = 20.0) -> None:
    """After start-up, build the index of each store with routing on, one at a
    time, so the first shopper after a deploy also gets document answers.
    At most _WARM_MAX stores, most recently created first."""
    limit = _WARM_MAX

    def run():
        time.sleep(delay_s)
        try:
            from doc_routing.config import mode_for
            from models import Tenant
            with app.app_context():
                rows = [t for t in Tenant.query.filter_by(status="active")
                        .order_by(Tenant.created_at.desc()).all()
                        if mode_for(t) != "off"][:limit]
                for t in rows:
                    key = t.db_name or t.license_id
                    loader = registry.get_loader(t)
                    get_context(t, loader)
                    # one store at a time: wait for this build before the next
                    for _ in range(600):
                        c = _contexts.get(key)
                        if c is None or not c.building:
                            break
                        time.sleep(0.5)
            if rows:
                logger.info(f"DocRoute: warm-up done for {len(rows)} store(s)")
        except Exception as e:
            logger.warning(f"DocRoute: warm-up stopped | {type(e).__name__}: {e}")

    threading.Thread(target=run, daemon=True, name="docroute-warmup").start()


def _build(key, rows, doc_key, store_loader, catalog_key) -> None:
    try:
        ctx = _contexts[key]
        units = miraq_units(load_miraq_docs()) + store_units(rows)
        docs = ctx.docs if ctx.doc_key == doc_key and ctx.docs is not None else DocIndex.build(units)
        catalog = (ctx.catalog if ctx.catalog_key == catalog_key and ctx.catalog is not None
                   else CatalogIndex.build(store_loader))
        cal = calibrate(docs, catalog) if docs is not None and catalog is not None else None
        with _lock:
            if docs is not None and catalog is not None and cal is not None:
                ctx.docs, ctx.catalog, ctx.calibration = docs, catalog, cal
                ctx.doc_key, ctx.catalog_key = doc_key, catalog_key
                ctx.store_kinds = _kinds_in(doc_key[0]) if doc_key else frozenset()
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
            _built.notify_all()


def reset_for_tests() -> None:
    with _lock:
        _contexts.clear()
