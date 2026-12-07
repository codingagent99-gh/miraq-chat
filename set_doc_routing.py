#!/usr/bin/env python3
"""
set_doc_routing.py - turn document answers off / shadow / on for a store.

Stored on the control-plane row as tenants.features["doc_routing"]. Read on
every chat message, so a change applies from the next message; no restart.

    python set_doc_routing.py                                  # show every store's setting
    python set_doc_routing.py --shop tiles.example.com shadow  # log only, shoppers see no change
    python set_doc_routing.py --shop tiles.example.com on      # answer from documents
    python set_doc_routing.py --shop tiles.example.com off
    python set_doc_routing.py --shop tiles.example.com default # remove the store's own setting

A store with no setting of its own is automatic: on as soon as it has a Store
Info page/policy or an uploaded document, off when it has none (unless
DOC_ROUTING_DEFAULT is set in .env, which then applies instead).

--shop matches the shopify domain, site domain or db name. Run on the server,
from the project folder (it needs the project's .env).

In shadow, each message logs one line to see what it WOULD have done:
    grep "DocRoute\\[" logs/...
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import text

import customer_data_db as cdb
from doc_routing.config import DEFAULT_MODE, MODES

KEY = "doc_routing"


def main() -> int:
    ap = argparse.ArgumentParser(description="Turn document answers off / shadow / on for a store.")
    ap.add_argument("--shop", help="store: shopify domain, site domain or db name")
    ap.add_argument("mode", nargs="?", choices=list(MODES) + ["default"])
    args = ap.parse_args()
    if args.mode and not args.shop:
        ap.error("give --shop to change a store's setting")

    tenants = cdb.list_tenants(args.shop, include_inactive=True)
    if not tenants:
        print("No matching store." if args.shop else "No stores.", file=sys.stderr)
        return 1

    eng = cdb.control_engine()
    try:
        with eng.begin() as conn:
            if args.mode:
                for t in tenants:
                    if args.mode == "default":
                        conn.execute(text("UPDATE tenants SET features = features - :k "
                                          "WHERE tenant_id = CAST(:id AS uuid)"), {"k": KEY, "id": t.tenant_id})
                    else:
                        conn.execute(text("UPDATE tenants SET features = COALESCE(features, '{}'::jsonb) "
                                          "|| jsonb_build_object(:k, CAST(:m AS text)) "
                                          "WHERE tenant_id = CAST(:id AS uuid)"),
                                     {"k": KEY, "m": args.mode, "id": t.tenant_id})
            ids = [t.tenant_id for t in tenants]
            rows = dict(conn.execute(text("SELECT tenant_id::text, features ->> :k FROM tenants "
                                          "WHERE tenant_id::text = ANY(:ids)"), {"k": KEY, "ids": ids}).all())
    finally:
        eng.dispose()

    for t in tenants:
        stored = rows.get(t.tenant_id)
        if stored in MODES:
            shown = stored
        elif DEFAULT_MODE is not None:
            shown = f"{DEFAULT_MODE} (DOC_ROUTING_DEFAULT)"
        else:
            shown = "auto (on when the store has documents)"
        print(f"{t.shop:<40} {t.status:<10} {shown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
