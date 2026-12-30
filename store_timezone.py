"""
The store's time zone, for showing when reply text was edited (the admin
pages and the reply text file).

Kept on the control-plane row as tenants.features["store_timezone"]: an IANA
name ("Asia/Kolkata") or a UTC offset ("+05:30", as WordPress gives it when
the site is set to an offset). Shopify stores: read from the shop
(shop.ianaTimezone) the first time it's needed. WordPress stores: the plugin
sends its site time zone with its reply text calls. Unknown: UTC.
"""

import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional

from chat_logger import get_logger

logger = get_logger("miraq_chat")

FEATURE_KEY = "store_timezone"
_OFFSET_RE = re.compile(r"^([+-])(\d{1,2}):?(\d{2})?$")


def _offset(value: str) -> Optional[tzinfo]:
    m = _OFFSET_RE.match(value)
    if not m:
        return None
    hours, minutes = int(m.group(2)), int(m.group(3) or 0)
    if hours > 14 or minutes >= 60:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if m.group(1) == "-" else delta, f"UTC{m.group(1)}{hours:02d}:{minutes:02d}")


def zone(value) -> Optional[tzinfo]:
    """A tzinfo for an IANA name or a UTC offset; None if it isn't one."""
    value = str(value or "").strip()
    if not value or len(value) > 64:
        return None
    if value[0] in "+-":
        return _offset(value)
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(value)
    except Exception:
        return None


def of(features: Optional[dict]) -> tzinfo:
    """The store's saved time zone, or UTC."""
    return zone((features or {}).get(FEATURE_KEY)) or timezone.utc


def remember(tenant, value) -> bool:
    """Save value as the store's time zone when it's valid and new. Doesn't
    commit. True if the row changed."""
    value = str(value or "").strip()
    if not zone(value):
        return False
    if (getattr(tenant, "features", None) or {}).get(FEATURE_KEY) == value:
        return False
    import tenant_features
    features = tenant_features.current(tenant)
    features[FEATURE_KEY] = value
    tenant.features = features  # reassign: plain JSONB has no in-place change tracking
    return True


def ensure_shopify(tenant) -> bool:
    """Shopify store without a saved time zone: read it from the shop and
    remember it. Doesn't commit. True if the row changed. Errors are logged:
    times then show in UTC."""
    if zone((getattr(tenant, "features", None) or {}).get(FEATURE_KEY)):
        return False
    try:
        from store_docs.shopify_fetch import _gql
        data = _gql(tenant, "query MiraqShopTimezone { shop { ianaTimezone } }")
        value = ((data or {}).get("shop") or {}).get("ianaTimezone")
    except Exception as e:
        logger.warning(f"store_timezone: shop lookup failed | tenant={getattr(tenant, 'tenant_id', '')} | "
                       f"{type(e).__name__}: {e}")
        return False
    return remember(tenant, value)


def format_time(iso: str, features: Optional[dict]) -> str:
    """"23 Dec 2026, 2:57 PM IST" in the store's time zone; "" if iso isn't a time."""
    try:
        when = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    local = when.astimezone(of(features))
    hour = local.strftime("%I").lstrip("0") or "12"
    label = local.tzname() or ""
    return f"{local.day} {local.strftime('%b %Y')}, {hour}:{local.strftime('%M %p')}" + (f" {label}" if label else "")
