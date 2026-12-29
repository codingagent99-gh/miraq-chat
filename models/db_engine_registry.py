"""
db_engine_registry.py — Per-tenant SQLAlchemy engine cache (keyed by db_name).

Kept SEPARATE from the loader registry on purpose: loaders consume RAM
(catalog + vectors) while engines consume Postgres connections. They evict
under different pressure and an evicted engine needs dispose() (returning its
pooled connections) whereas an evicted loader needs nothing. Two small
independent LRUs are simpler than one coupled cache.
"""

from __future__ import annotations
import os
import re
import threading
from collections import OrderedDict

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

from chat_logger import get_logger

logger = get_logger("miraq_chat")

_MAX_RESIDENT_ENGINES = int(os.getenv("TENANT_ENGINE_LRU_SIZE", "35"))

# Tiny pools — many tenants share one Postgres instance, so per-tenant
# connection count must stay low.
_POOL_SIZE = 1
_MAX_OVERFLOW = 2
_POOL_RECYCLE = 1800  # seconds

# Postgres identifier safety: db names are interpolated into the DSN, so we
# validate them hard. (CREATE DATABASE in Phase 4 has the same requirement.)
_VALID_DB_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")

# Columns the per-store tables gained after stores already had them:
# (table, column, type, statement that fills existing rows). Added when a
# store's database is first opened, before anything reads it: every chat query
# names all the model's columns, so one without the column would fail. New
# stores get them from create_all.
_ADDED_COLUMNS = (
    # Dec 2026. Website chat ids are uuid4, WhatsApp/Instagram ones uuid5
    # (store_registry._is_channel_session_id); which of the two an older uuid5
    # chat is isn't known, so it stays NULL until its next message.
    ("conversations", "channel", "VARCHAR(20)",
     "UPDATE conversations SET channel = 'website' WHERE substr(id::text, 15, 1) = '4'"),
)


class DBEngineRegistry:
    def __init__(self, base_dsn: str):
        """
        Args:
            base_dsn: a libpq DSN whose database name is swapped per tenant,
                      e.g. postgresql://user:pass@host:5432/  — the path is
                      replaced with each tenant's db_name.
        """
        self._base_dsn = base_dsn
        self._engines: "OrderedDict[str, Engine]" = OrderedDict()
        self._lock = threading.Lock()
        self._columns_ready: set = set()    # db_names whose _ADDED_COLUMNS are in place
        self._column_locks: dict = {}       # db_name -> lock, so stores don't wait for each other

    def _dsn_for(self, db_name: str) -> str:
        # Replace only the database path segment of the base DSN.
        head, _sep, _old = self._base_dsn.rpartition("/")
        return f"{head}/{db_name}"

    def get_engine(self, db_name: str) -> Engine:
        eng = self._cached_engine(db_name)
        if db_name not in self._columns_ready:
            self._add_missing_columns(db_name, eng)
        return eng

    def _add_missing_columns(self, db_name: str, eng: Engine) -> None:
        """
        Add any of _ADDED_COLUMNS this store's database lacks; once per process.
        Never raises: a database that is missing or down fails on the caller's
        own query, as it did before, and this is tried again next time.
        """
        with self._column_locks.setdefault(db_name, threading.Lock()):
            if db_name in self._columns_ready:
                return
            try:
                db = inspect(eng)
                complete = True
                for table, column, ddl, fill in _ADDED_COLUMNS:
                    if not db.has_table(table):
                        complete = False   # still being set up; create_all adds the column
                    elif column not in {c["name"] for c in db.get_columns(table)}:
                        with eng.begin() as conn:
                            # Don't hold up chats behind a long-running query.
                            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}"))
                            conn.execute(text(fill))
                        logger.info(f"DBEngineRegistry: added {table}.{column} | db={db_name}")
                if complete:
                    self._columns_ready.add(db_name)
            except Exception as e:
                logger.error(f"DBEngineRegistry: columns not checked | db={db_name} | {type(e).__name__}: {e}")

    def _cached_engine(self, db_name: str) -> Engine:
        if not _VALID_DB_NAME.match(db_name or ""):
            raise ValueError(f"Unsafe/invalid tenant db_name: {db_name!r}")

        with self._lock:
            eng = self._engines.get(db_name)
            if eng is not None:
                self._engines.move_to_end(db_name)  # mark most-recently-used
                return eng

            eng = create_engine(
                self._dsn_for(db_name),
                pool_size=_POOL_SIZE,
                max_overflow=_MAX_OVERFLOW,
                pool_recycle=_POOL_RECYCLE,
                pool_pre_ping=True,
                future=True,
                # Error messages would otherwise include the statement's values
                # (shopper data) and end up in logs. customer_crypto.py.
                hide_parameters=True,
            )
            self._engines[db_name] = eng
            logger.info(f"DBEngineRegistry: created engine | db={db_name}")

            # Insert-triggered eviction: pop oldest past the cap, synchronously.
            while len(self._engines) > _MAX_RESIDENT_ENGINES:
                old_name, old_eng = self._engines.popitem(last=False)
                try:
                    old_eng.dispose()
                    logger.info(f"DBEngineRegistry: evicted+disposed | db={old_name}")
                except Exception as e:
                    logger.error(
                        f"DBEngineRegistry: dispose failed | db={old_name} | error={e}",
                        exc_info=True,
                    )
            return eng

    def dispose_for(self, db_name: str) -> None:
        """
        Remove and dispose the engine for a specific tenant database.
        Called during teardown before DROP DATABASE — ensures no pooled
        connections are open when the drop runs.
        """
        with self._lock:
            eng = self._engines.pop(db_name, None)
            self._columns_ready.discard(db_name)
        if eng is not None:
            try:
                eng.dispose()
                logger.info(f"DBEngineRegistry: disposed engine | db={db_name}")
            except Exception as e:
                logger.error(f"DBEngineRegistry: dispose failed | db={db_name} | error={e}", exc_info=True)

    def dispose_all(self):
        with self._lock:
            for name, eng in self._engines.items():
                try:
                    eng.dispose()
                except Exception:
                    pass
            self._engines.clear()