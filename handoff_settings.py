"""
handoff_settings.py — a store's own "talk to a person" settings.

Stored on the control-plane row as tenants.features["handoff"]:

    {
        "enabled":        true,
        "whatsapp_phone": "919876543210",   # digits only, international format
        "prefill":        "Hi, I need help with an order"
    }

Set from the WordPress plugin's Support tab, which reaches the backend two
ways (same pattern as branding):
  * POST /webhooks/woocommerce/<license_id>/support-push   right after a save
  * the "handoff" block of GET miraq/v1/branding           on the 24h sweep

On Shopify it is set from the embedded admin page's Human support section
(POST /shopify/admin/support in routes/shopify_admin.py), custom apps only
for now.

Fail-safe: a store that has not set this up, has switched it off, or holds a
number that is not a plausible international number gets NO link — the
handler answers with its "can't connect you" reply instead. There is no
global fallback number: in a multi-store backend any default would send one
store's shoppers to somebody else's WhatsApp.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

FEATURE_KEY = "handoff"

# E.164 allows at most 15 digits; 8 is the shortest real-world country code +
# subscriber number we accept. Anything outside this opens a dead chat.
_MIN_DIGITS = 8
_MAX_DIGITS = 15
PREFILL_MAX_LEN = 200


@dataclass(frozen=True)
class HandoffSettings:
    enabled: bool = False
    whatsapp_phone: str = ""
    prefill: str = ""

    @property
    def usable(self) -> bool:
        """True only when a WhatsApp link can safely be shown."""
        return self.enabled and is_valid_phone(self.whatsapp_phone)


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def is_valid_phone(digits: str) -> bool:
    return bool(digits) and _MIN_DIGITS <= len(digits) <= _MAX_DIGITS and not digits.startswith("0")


def normalize(raw) -> Optional[dict]:
    """Clean a handoff block from the plugin into the stored shape.

    Returns None when `raw` is not a dict, so callers can tell "nothing sent"
    (leave the stored value alone) from "sent and switched off".
    """
    if not isinstance(raw, dict):
        return None
    prefill = str(raw.get("prefill") or "").strip()[:PREFILL_MAX_LEN]
    return {
        "enabled":        bool(raw.get("enabled")),
        "whatsapp_phone": _digits(raw.get("whatsapp_phone")),
        "prefill":        prefill,
    }


def from_features(features: Optional[dict]) -> HandoffSettings:
    raw = (features or {}).get(FEATURE_KEY)
    clean = normalize(raw)
    if clean is None:
        return HandoffSettings()
    return HandoffSettings(**clean)


def apply_to_tenant(tenant, raw) -> bool:
    """Write a handoff block onto tenant.features. Does NOT commit.

    Returns False (and changes nothing) when `raw` is not a handoff block —
    e.g. an older plugin whose branding route has no "handoff" key.
    """
    clean = normalize(raw)
    if clean is None:
        return False
    import tenant_features
    features = tenant_features.current(tenant)
    features[FEATURE_KEY] = clean
    tenant.features = features  # reassign: plain JSONB has no in-place change tracking
    return True
