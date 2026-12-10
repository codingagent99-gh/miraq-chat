"""
Single source of truth for which e-commerce backend this deployment runs.

WHY THIS MODULE EXISTS
----------------------
ECOMMERCE_BACKEND used to be read independently in THREE places
(app_config.py, store_loader/config.py, ecommerce/__init__.py), each with its
own silent `"woocommerce"` fallback. Every Shopify safety net in the codebase
keys off that one value:

  * woo_client.execute()             blocks all WooCommerce HTTP calls
  * bulk_order_parser.py (Step 0)    forces self-scoped ordering, no rep/company
  * routes/chat.py                   bounces the rep multi-recipient flow

so an unset or misspelt env var stood all three of them down at once and the
request proceeded against the wrong store, with nothing in the log but a 404
warning from a customer id the other platform had never heard of.

This is the same split-brain the frontend already hit with VITE_PLATFORM, and
the same remedy: one module owns the decision, everything else imports it.

Import ECOMMERCE_BACKEND from here. Do not call os.getenv for it anywhere else.

MULTI-STORE (Dec 2026): the platform is per store, not per deployment. Every
request resolves it from its own tenant row (current_backend() below), and
each store's catalog loader uses its own TenantConfig. So ECOMMERCE_BACKEND
in .env is now OPTIONAL:
  * unset          the deployment has no default platform. current_backend()
                   with no store bound raises instead of guessing, so nothing
                   can silently run against the wrong platform.
  * set            still validated: an unrecognised value (a typo) raises at
                   import time. It is then only the fallback for code that has
                   no store bound, as before.
"""

import os
from dotenv import load_dotenv

load_dotenv()

VALID_ECOMMERCE_BACKENDS = frozenset({"woocommerce", "shopify"})

_raw_backend = os.getenv("ECOMMERCE_BACKEND")

# The deployment-wide fallback, or None when .env doesn't set one (see the
# module docstring). Never a silent "woocommerce": guessing let a Shopify
# store be served a WooCommerce catalogue with every platform guard down.
ECOMMERCE_BACKEND = _raw_backend.strip().lower() if _raw_backend and _raw_backend.strip() else None

if ECOMMERCE_BACKEND is not None and ECOMMERCE_BACKEND not in VALID_ECOMMERCE_BACKENDS:
    raise RuntimeError(
        f"ECOMMERCE_BACKEND={_raw_backend!r} is not a recognised backend. "
        "Valid values: " + ", ".join(sorted(VALID_ECOMMERCE_BACKENDS))
        + ". Or remove it: the platform comes from each store's tenant row."
    )

# Convenience aliases, so call sites read as intent rather than string compare.
IS_SHOPIFY     = ECOMMERCE_BACKEND == "shopify"
IS_WOOCOMMERCE = ECOMMERCE_BACKEND == "woocommerce"

# ── Per-tenant backend (multi-store) ────────────────────────────────────────

def current_backend() -> str:
    """
    The backend for the tenant bound to the current request.

    Resolution order:
      1. g.ecommerce_backend  — set by register_before_request from the
                                Tenant row (validated; an unknown value raises
                                rather than silently becoming WooCommerce).
      2. g.store_loader       — its TenantConfig.ecommerce_backend, for code
                                paths that bound a loader without the flag.
      3. ECOMMERCE_BACKEND    — optional deployment fallback from .env, for
                                code that has no tenant context at all.

    With no store bound and no ECOMMERCE_BACKEND, raises RuntimeError rather
    than guessing a platform.
    """
    override = None
    loader = None
    try:
        from flask import g, has_app_context
        if has_app_context():
            override = g.__dict__.get("ecommerce_backend")
            loader = g.__dict__.get("store_loader")
    except Exception:
        override, loader = None, None

    if override:
        value = str(override).strip().lower()
        if value not in VALID_ECOMMERCE_BACKENDS:
            raise RuntimeError(
                f"g.ecommerce_backend={override!r} is not a recognised "
                "backend. Valid values: " + ", ".join(sorted(VALID_ECOMMERCE_BACKENDS))
            )
        return value

    if loader is not None:
        value = str(getattr(loader, "ecommerce_backend", "") or "").strip().lower()
        if value in VALID_ECOMMERCE_BACKENDS:
            return value

    if ECOMMERCE_BACKEND is None:
        raise RuntimeError(
            "current_backend(): no store is bound to this request, so its "
            "platform is unknown, and ECOMMERCE_BACKEND is not set as a "
            "fallback. Bind the tenant first (store_registry.bind_tenant_db / "
            "a tenant-scoped request) instead of guessing."
        )
    return ECOMMERCE_BACKEND


def is_shopify() -> bool:
    """True when the current request's tenant is a Shopify store."""
    return current_backend() == "shopify"