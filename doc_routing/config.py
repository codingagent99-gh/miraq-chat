"""
doc_routing/config.py — settings for document routing (all from .env).

These are generic tuning knobs, not knowledge about any document or topic:
which document answers what is learned from each store's own data
(doc_routing/calibrate.py).

    DOC_ROUTING_DEFAULT     off | shadow | on   for stores without their own setting
                            (tenants.features["doc_routing"], set with set_doc_routing.py).
                            Not set (the normal case): automatic — on for a store
                            that has at least one Store Info page/policy or uploaded
                            document, off for one that has none.
    MIRAQ_DOCS_DIR          folder of our own .docx documents (privacy policy, terms…),
                            answered for every store. Optional docs.json in it:
                            {"privacy_policy.docx": {"title": "...", "url": "https://..."}}
    DOC_BM25_WEIGHT         share of exact-word matching mixed into the meaning-based
                            score when choosing the passage (default 0.15)
    CATALOG_MAX_ITEMS       catalog phrases indexed per store (default 4000)
    CAL_SAMPLE              examples per side used for calibration (default 300)
    CAL_MIN_EXAMPLES        fewer than this on either side = not enough data, stand aside (default 5)
    CAL_BAND_MIN / _MAX     limits on the learned "uncertain" band (default 0.01 / 0.10)
"""

from __future__ import annotations

import os

MODES = ("off", "shadow", "on")

# None = automatic (see mode_for). A value in .env applies to every store
# without its own setting, documents or not.
DEFAULT_MODE = os.getenv("DOC_ROUTING_DEFAULT", "").strip().lower() or None
if DEFAULT_MODE is not None and DEFAULT_MODE not in MODES:
    DEFAULT_MODE = "off"

MIRAQ_DOCS_DIR = os.getenv("MIRAQ_DOCS_DIR", "").strip()
BUILT_DIR = os.getenv(
    "MIRAQ_DOCS_BUILT_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policy_search", "built"),
)

BM25_WEIGHT = float(os.getenv("DOC_BM25_WEIGHT", "0.15"))
CATALOG_MAX_ITEMS = int(os.getenv("CATALOG_MAX_ITEMS", "4000"))
CAL_SAMPLE = int(os.getenv("CAL_SAMPLE", "300"))
CAL_MIN_EXAMPLES = int(os.getenv("CAL_MIN_EXAMPLES", "5"))
CAL_BAND_MIN = float(os.getenv("CAL_BAND_MIN", "0.01"))
CAL_BAND_MAX = float(os.getenv("CAL_BAND_MAX", "0.10"))


def mode_for(features, tenant=None) -> str:
    """off | shadow | on for this store.

    `features`: the tenant's features dict, or the tenant itself; `tenant` is
    needed for the automatic case when only the dict is passed. In order:
      1. the store's own setting (set_doc_routing.py) — anything unrecognised is off;
      2. DOC_ROUTING_DEFAULT, if set in .env;
      3. automatic: on when the store has a Store Info page/policy or an
         uploaded document, off when it has none. So a store admin only has to
         add a document; removing them all switches it off again.
    """
    if not isinstance(features, dict):
        tenant = tenant if tenant is not None else features
        features = getattr(features, "features", None) or {}
    raw = features.get("doc_routing")
    if raw:
        raw = str(raw).strip().lower()
        return raw if raw in MODES else "off"
    if DEFAULT_MODE is not None:
        return DEFAULT_MODE
    return "on" if (tenant is not None and has_store_documents(tenant)) else "off"


def has_store_documents(tenant) -> bool:
    """At least one Store Info page/policy or uploaded document. False on any problem."""
    if not getattr(tenant, "db_name", None):
        return False
    try:
        from store_docs.storage import signature
        from store_docs.uploads import upload_signature
        return bool(signature(tenant)) or bool(upload_signature(tenant))
    except Exception:
        return False
