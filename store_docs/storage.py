"""
store_docs/storage.py — read and write a store's store_documents rows.

Always goes through the store's own engine (engine registry), never the
request-bound session: the daily sweep runs with no request context, where
db.session would land in the control-plane database.

The table is created on first use for stores provisioned before it existed
(new stores get it at provisioning: routes/provisioning._per_tenant_tables),
the same pattern as services/whats_new and channel_link.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from sqlalchemy import delete, select

from chat_logger import get_logger

logger = get_logger("miraq_chat")

KINDS = ("shipping", "returns", "faq", "privacy")

_ensured: set = set()
_ensure_lock = threading.Lock()


def _engine(tenant):
    from store_registry import get_engine_registry
    registry = get_engine_registry()
    if registry is None or not getattr(tenant, "db_name", None):
        return None
    return registry.get_engine(tenant.db_name)


def _table():
    from models.store_document import StoreDocument
    return StoreDocument.__table__


def ensure_table(tenant) -> bool:
    if not tenant or not tenant.db_name:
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


def load_documents(tenant) -> List[dict]:
    """All of the store's documents as plain dicts ([] if none / unavailable)."""
    try:
        if not ensure_table(tenant):
            return []
        t = _table()
        with _engine(tenant).connect() as conn:
            return [dict(r._mapping) for r in conn.execute(select(t))]
    except Exception as e:
        logger.warning(f"store_docs: could not read documents | db={getattr(tenant, 'db_name', None)} | {e}")
        return []


def signature(tenant) -> Optional[Tuple]:
    """Cheap fingerprint of the stored documents, for cache checks. None on error."""
    try:
        if not ensure_table(tenant):
            return None
        t = _table()
        with _engine(tenant).connect() as conn:
            rows = conn.execute(select(t.c.kind, t.c.fetched_at).order_by(t.c.kind)).all()
        return tuple((k, f.isoformat() if f else "") for k, f in rows)
    except Exception as e:
        logger.warning(f"store_docs: could not read signature | db={getattr(tenant, 'db_name', None)} | {e}")
        return None


def replace_documents(tenant, docs: List[dict]) -> None:
    """Make the table hold exactly `docs` (one per kind). One transaction."""
    if not ensure_table(tenant):
        raise RuntimeError("store database unavailable")
    t = _table()
    now = datetime.now(timezone.utc)
    with _engine(tenant).begin() as conn:
        conn.execute(delete(t))
        for d in docs:
            conn.execute(t.insert().values(
                kind=d["kind"], page_id=int(d["page_id"]), title=d.get("title") or "",
                url=d.get("url") or "", modified_gmt=d.get("modified_gmt"),
                sections=d.get("sections") or [], faq=d.get("faq") or [],
                fetched_at=d.get("fetched_at") or now,
            ))
