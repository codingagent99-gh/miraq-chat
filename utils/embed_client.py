"""
utils/embed_client.py — the chat workers' client for embed_service.

Deliberately tiny: no model, no torch, no sentence-transformers here (do NOT
import utils/embeddings.py from the chat path — it imports sentence-transformers
at module level, which pulls torch into every worker). numpy is imported only
when a vector is actually needed.

embed(texts) returns an (n, dim) float32 array of L2-normalised vectors, or
None on ANY problem (service down, slow, bad answer). Callers treat None as
"routing unavailable" and carry on as if document routing were off.

Bulk calls (indexing a store's documents and catalog) go through
utils/embed_cache.py first, so a rebuild only sends the service the text it
hasn't embedded before with the current model. A single shopper message is
never looked up there (it has its own small in-memory cache below).

Env:
    EMBED_SERVICE_URL       default http://127.0.0.1:5022
    EMBED_QUERY_TIMEOUT_S   default 1.0   (one shopper message, on the request path)
    EMBED_BULK_TIMEOUT_S    default 30    (indexing documents / catalog, off the request path)
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from typing import List, Optional

import requests

from chat_logger import get_logger

logger = get_logger("miraq_chat")

SERVICE_URL = os.getenv("EMBED_SERVICE_URL", "http://127.0.0.1:5022").rstrip("/")
QUERY_TIMEOUT = float(os.getenv("EMBED_QUERY_TIMEOUT_S", "1.0"))
BULK_TIMEOUT = float(os.getenv("EMBED_BULK_TIMEOUT_S", "30"))
BATCH = 256

# After a failure, don't hammer a dead service on every message.
_RETRY_AFTER_S = 30.0
_down_until = 0.0
_model_name: Optional[str] = None

_qcache: "OrderedDict[str, object]" = OrderedDict()
_QCACHE_MAX = 512
_qlock = threading.Lock()


def model_name() -> Optional[str]:
    """Name of the model the service last answered with (None until first call)."""
    return _model_name


def _current_model(timeout: float = 5.0) -> Optional[str]:
    """The model the service runs. Known after any embed call; otherwise asks
    /health once. None if the service can't say."""
    global _model_name
    if _model_name:
        return _model_name
    try:
        resp = requests.get(f"{SERVICE_URL}/health", timeout=timeout)
        resp.raise_for_status()
        _model_name = resp.json().get("model") or None
    except Exception:
        return None
    return _model_name


def _post(texts: List[str], timeout: float, query: bool = False):
    global _down_until, _model_name
    import numpy as np
    resp = requests.post(f"{SERVICE_URL}/embed",
                         json={"texts": texts, "kind": "query" if query else "passage"}, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    vecs = np.asarray(data["vectors"], dtype="float32")
    if vecs.shape[0] != len(texts):
        raise ValueError("vector count mismatch")
    _model_name = data.get("model")
    return vecs


def embed(texts: List[str], bulk: bool = False, query: bool = False):
    """(n, dim) vectors, or None if the service can't be used right now.

    query=True for anything that plays the part of a shopper's message (the
    message itself, and the calibration examples standing in for one);
    documents and catalog entries are passages."""
    global _down_until
    if not texts:
        return None
    if bulk:
        return _embed_bulk(texts, query)
    return _embed_service(texts, QUERY_TIMEOUT, query)


def _embed_bulk(texts: List[str], query: bool):
    """Cached vectors for text seen before with this model; the service for the rest."""
    from utils import embed_cache
    kind = "query" if query else "passage"
    model = _current_model() if embed_cache.ENABLED else None
    hits = embed_cache.get_many(model, kind, texts) if model else {}
    if len(hits) == len(texts):
        import numpy as np
        return np.vstack([hits[i] for i in range(len(texts))])

    missing = [i for i in range(len(texts)) if i not in hits]
    fresh = _embed_service([texts[i] for i in missing], BULK_TIMEOUT, query)
    if fresh is None:
        return None
    if hits and _model_name != model:
        # The service changed model since we looked: the cached vectors belong to
        # the old one and can't be mixed with these. Embed everything now.
        logger.info(f"embed_client: model changed ({model} -> {_model_name}); re-embedding all")
        return _embed_bulk(texts, query) if _model_name else None
    if _model_name:
        embed_cache.put_many(_model_name, kind, [texts[i] for i in missing], fresh)
    if hits:
        logger.info(f"embed_client: {len(hits)}/{len(texts)} vectors from cache, embedded {len(missing)}")
    if not hits:
        return fresh
    import numpy as np
    out = np.empty((len(texts), fresh.shape[1]), dtype="float32")
    for k, i in enumerate(missing):
        out[i] = fresh[k]
    for i, v in hits.items():
        if v.shape[0] != fresh.shape[1]:
            return _embed_service(texts, BULK_TIMEOUT, query)     # dimension changed: start clean
        out[i] = v
    return out


def _embed_service(texts: List[str], timeout: float, query: bool):
    global _down_until
    if time.time() < _down_until:
        return None
    try:
        import numpy as np
        parts = [_post(texts[i:i + BATCH], timeout, query) for i in range(0, len(texts), BATCH)]
        return np.vstack(parts) if len(parts) > 1 else parts[0]
    except Exception as e:
        _down_until = time.time() + _RETRY_AFTER_S
        logger.warning(f"embed_client: service unavailable ({type(e).__name__}: {e}); "
                       f"document routing stands aside for {_RETRY_AFTER_S:.0f}s")
        return None


def embed_query(text: str):
    """One shopper message -> (dim,) vector or None. Small in-memory cache."""
    key = (text or "").strip().lower()
    if not key:
        return None
    with _qlock:
        hit = _qcache.get(key)
        if hit is not None:
            _qcache.move_to_end(key)
            return hit
    vecs = embed([text], query=True)
    if vecs is None:
        return None
    vec = vecs[0]
    with _qlock:
        _qcache[key] = vec
        if len(_qcache) > _QCACHE_MAX:
            _qcache.popitem(last=False)
    return vec


def reset_for_tests() -> None:
    global _down_until, _model_name
    _down_until = 0.0
    _model_name = None
    with _qlock:
        _qcache.clear()
