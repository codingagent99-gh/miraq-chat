"""
utils/embed_cache.py — remembers the vectors embed_service has already
computed, so rebuilding a store's index only embeds text it hasn't seen.

Keyed by the embedding model, the kind ("passage" / "query") and a SHA-256 of
the exact text — never by a document, page or file name. So it can't hand
back an old version of anything: edited text is different text, a different
key, and gets embedded fresh; the same text always gives the same vector with
the same model, so a hit is exactly what re-embedding would return. What goes
INTO an index is still decided by the store's current documents and catalog
on every rebuild (doc_routing/context.py); this only skips repeat work.

One table, embedding_cache, in the control database (shared by every worker
and kept across restarts), created on first use. About 1.5 KB a row with the
384-dimension model. Rows unused for EMBED_CACHE_TTL_DAYS are removed.

Env:
    EMBED_CACHE            on (default) | off — off = embed everything every time
    EMBED_CACHE_TTL_DAYS   default 30

Any database problem is logged and treated as a miss: the cache can make
indexing faster, never break it.

    python -m utils.embed_cache --stats
    python -m utils.embed_cache --clear [--model NAME]
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import (Column, DateTime, Integer, LargeBinary, MetaData, String, Table, and_,
                        delete, func, select, update)

from chat_logger import get_logger

logger = get_logger("miraq_chat")

ENABLED = os.getenv("EMBED_CACHE", "on").strip().lower() not in ("off", "0", "false", "no")
TTL_DAYS = int(os.getenv("EMBED_CACHE_TTL_DAYS", "30"))

_CHUNK = 500                       # hashes per SELECT ... IN (...)
_TOUCH_AFTER = timedelta(days=1)   # refresh last_used_at at most daily per row
_PRUNE_EVERY_S = 3600.0
_WARN_EVERY_S = 300.0

_meta = MetaData()
table = Table(
    "embedding_cache", _meta,
    Column("model", String(200), primary_key=True),
    Column("kind", String(8), primary_key=True),          # passage | query
    Column("text_hash", String(64), primary_key=True),    # sha256 of the exact text
    Column("dim", Integer, nullable=False),
    Column("vector", LargeBinary, nullable=False),        # float32, L2-normalised
    Column("last_used_at", DateTime(timezone=True), nullable=False, index=True),
)

_engine = None
_ready = False
_lock = threading.Lock()
_last_prune = 0.0
_last_warn = 0.0


def _get_engine():
    global _engine
    if _engine is None:
        from sqlalchemy import create_engine
        dsn = os.getenv("DATABASE_URL")          # the control database, same as server.py
        if not dsn:
            raise RuntimeError("DATABASE_URL is not set")
        _engine = create_engine(dsn, pool_pre_ping=True, pool_size=2, max_overflow=2,
                                hide_parameters=True, future=True)
    return _engine


def _ensure() -> bool:
    global _ready
    if _ready:
        return True
    with _lock:
        if not _ready:
            _meta.create_all(bind=_get_engine(), tables=[table], checkfirst=True)
            _ready = True
    return True


def _warn(msg: str) -> None:
    global _last_warn
    now = time.time()
    if now - _last_warn >= _WARN_EVERY_S:
        _last_warn = now
        logger.warning(f"embed_cache: {msg} — embedding without the cache")


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_many(model: str, kind: str, texts: List[str]) -> Dict[int, object]:
    """{index in texts: vector} for the texts already cached. {} on any problem."""
    if not ENABLED or not model or not texts:
        return {}
    try:
        import numpy as np
        _ensure()
        hashes = [text_hash(t) for t in texts]
        found: Dict[str, object] = {}
        stale: List[str] = []
        cutoff = datetime.now(timezone.utc) - _TOUCH_AFTER
        with _get_engine().connect() as conn:
            uniq = list(dict.fromkeys(hashes))
            for i in range(0, len(uniq), _CHUNK):
                chunk = uniq[i:i + _CHUNK]
                rows = conn.execute(
                    select(table.c.text_hash, table.c.dim, table.c.vector, table.c.last_used_at)
                    .where(table.c.model == model, table.c.kind == kind, table.c.text_hash.in_(chunk))
                ).all()
                for h, dim, blob, used in rows:
                    vec = np.frombuffer(blob, dtype="float32")
                    if vec.shape[0] != dim:
                        continue
                    found[h] = vec
                    if used is not None:
                        used = used if used.tzinfo else used.replace(tzinfo=timezone.utc)
                        if used < cutoff:
                            stale.append(h)
        if stale:
            _touch(model, kind, stale)
        _maybe_prune()
        return {i: found[h] for i, h in enumerate(hashes) if h in found}
    except Exception as e:
        _warn(f"lookup failed ({type(e).__name__}: {e})")
        return {}


def put_many(model: str, kind: str, texts: List[str], vectors) -> None:
    """Remember vectors for texts (already-cached ones are left as they are)."""
    if not ENABLED or not model or not texts:
        return
    try:
        import numpy as np
        _ensure()
        now = datetime.now(timezone.utc)
        rows, seen = [], set()
        for t, v in zip(texts, vectors):
            h = text_hash(t)
            if h in seen:
                continue
            seen.add(h)
            v = np.asarray(v, dtype="float32")
            rows.append({"model": model, "kind": kind, "text_hash": h, "dim": int(v.shape[0]),
                         "vector": v.tobytes(), "last_used_at": now})
        if not rows:
            return
        eng = _get_engine()
        if eng.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        with eng.begin() as conn:
            for i in range(0, len(rows), _CHUNK):
                conn.execute(insert(table).values(rows[i:i + _CHUNK]).on_conflict_do_nothing())
    except Exception as e:
        _warn(f"store failed ({type(e).__name__}: {e})")


def _touch(model: str, kind: str, hashes: List[str]) -> None:
    now = datetime.now(timezone.utc)
    with _get_engine().begin() as conn:
        for i in range(0, len(hashes), _CHUNK):
            conn.execute(update(table)
                         .where(table.c.model == model, table.c.kind == kind,
                                table.c.text_hash.in_(hashes[i:i + _CHUNK]))
                         .values(last_used_at=now))


def _maybe_prune() -> None:
    global _last_prune
    now = time.time()
    if now - _last_prune < _PRUNE_EVERY_S:
        return
    _last_prune = now
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=TTL_DAYS)
        with _get_engine().begin() as conn:
            n = conn.execute(delete(table).where(table.c.last_used_at < cutoff)).rowcount
        if n:
            logger.info(f"embed_cache: removed {n} vector(s) unused for {TTL_DAYS} days")
    except Exception as e:
        _warn(f"prune failed ({type(e).__name__}: {e})")


def stats() -> List[tuple]:
    _ensure()
    with _get_engine().connect() as conn:
        return conn.execute(
            select(table.c.model, table.c.kind, func.count(), func.min(table.c.last_used_at),
                   func.max(table.c.last_used_at))
            .group_by(table.c.model, table.c.kind).order_by(table.c.model, table.c.kind)
        ).all()


def clear(model: Optional[str] = None) -> int:
    _ensure()
    stmt = delete(table) if not model else delete(table).where(and_(table.c.model == model))
    with _get_engine().begin() as conn:
        return conn.execute(stmt).rowcount


def reset_for_tests(engine=None) -> None:
    global _engine, _ready, _last_prune, _last_warn
    _engine, _ready, _last_prune, _last_warn = engine, False, 0.0, 0.0


if __name__ == "__main__":
    import argparse
    try:
        from dotenv import load_dotenv
        load_dotenv(".env")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="MiraQ embedding cache")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--stats", action="store_true", help="rows per model and kind")
    g.add_argument("--clear", action="store_true", help="delete cached vectors")
    ap.add_argument("--model", help="with --clear: only this model's vectors")
    args = ap.parse_args()
    if args.stats:
        rows = stats()
        if not rows:
            print("embedding_cache is empty")
        for model, kind, n, oldest, newest in rows:
            print(f"{model:40} {kind:8} {n:8} vectors | last used {oldest} … {newest}")
    else:
        print(f"deleted {clear(args.model)} cached vector(s)")
