"""
doc_routing/config.py — settings for document routing (all from .env).

These are generic tuning knobs, not knowledge about any document or topic:
which document answers what is learned from each store's own data
(doc_routing/calibrate.py).

    DOC_ROUTING_DEFAULT     off | shadow | on   for stores without their own setting
                            (tenants.features["doc_routing"], set with set_doc_routing.py).
                            Default off: no change to the chat at all.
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

DEFAULT_MODE = os.getenv("DOC_ROUTING_DEFAULT", "off").strip().lower()
if DEFAULT_MODE not in MODES:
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


def mode_for(features) -> str:
    """off | shadow | on for this store. `features`: the tenant's features dict
    (or the tenant itself). Anything unrecognised is off."""
    if not isinstance(features, dict):
        features = getattr(features, "features", None) or {}
    raw = features.get("doc_routing") or DEFAULT_MODE
    raw = str(raw).strip().lower()
    return raw if raw in MODES else "off"
