"""
api_builder/shopify_graphql_executor.py — GraphQL-backed product search for Shopify.

Replaces ShopifyQueryExecutor (in-memory) as the chat pipeline's product
search engine when ECOMMERCE_BACKEND=shopify.

Translation layer
─────────────────
filter_builder.py serialises the classifier's entities into a query body:

    {
        "filters": {
            "relation": "AND",
            "conditions": [
                {"taxonomy": "product_tag",  "terms": ["matte"],   "operator": "IN"},
                {"taxonomy": "finish",        "terms": ["honed"],   "operator": "IN"},
                {"taxonomy": "product_cat",   "terms": ["wall-tiles"], "operator": "IN"},
            ]
        },
        "search":       "marble",
        "price":        {"min": 20, "max": 100},
        "stock_status": "instock",
        "ids":          [42],          # product_id fast-path
        "page":         1,
        "per_page":     20,
    }

This executor translates that body into the two-layer filter approach:

    Layer 1 — Shopify Admin GraphQL (native narrowing)
        • Tags    → query string  "tag:matte AND tag:honed"
        • Collections → collection.products() query, parallel for OR
        • Mixed OR (tag + option at same level) → skip tag pre-filter
        • price / stock / search → Python post-filter only

    Layer 2 — Python post-filter (variant-level, authoritative)
        • Variant selectedOptions  (e.g. Finish=Honed)
        • Price range
        • Stock (availableForSale)
        • Tags (re-verified — Python is source of truth)
        • Free-text (name + description + tag names + variant option values)

Collection slug → GID resolution
─────────────────────────────────
lookup_builder drops _shopify_gid when building category_by_key, so we
walk store_loader.categories (the raw list) to map slug → GID.
"""

import concurrent.futures
import re
from typing import Optional

import requests as http_requests

from app_config import SHOPIFY_API_VERSION
from store_loader.shopify_fetcher import is_hidden_collection
from chat_logger import get_logger
from models.shopify_token import ShopifyToken
from api_builder import shopify_search_diag

logger = get_logger("miraq_chat")

_MAX_FETCH  = 250
_BATCH_SIZE = 50


# ══════════════════════════════════════════════════════════════
# GraphQL queries  (identical to the ones in shopify_products.py)
# ══════════════════════════════════════════════════════════════

_PRODUCTS_GQL = """
query ($query: String!, $first: Int!, $after: String) {
  products(first: $first, after: $after, query: $query) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id title handle tags status
        images(first: 5) { edges { node { url altText } } }
        collections(first: 50) { edges { node { id handle title } } }
        variants(first: 100) {
          pageInfo { hasNextPage endCursor }
          edges {
            node {
              id title price availableForSale
              selectedOptions { name value }
              image { url }
            }
          }
        }
      }
    }
  }
}
"""

_COLLECTION_GQL = """
query ($collectionId: ID!, $first: Int!, $after: String) {
  collection(id: $collectionId) {
    id title
    products(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges {
        node {
          id title handle tags status
          images(first: 5) { edges { node { url altText } } }
          collections(first: 50) { edges { node { id handle title } } }
          variants(first: 100) {
            pageInfo { hasNextPage endCursor }
            edges {
              node {
                id title price availableForSale
                selectedOptions { name value }
                image { url }
              }
            }
          }
        }
      }
    }
  }
}
"""


# Remaining variants of ONE product, for products with more than the 100
# variants embedded in the queries above. Same node fields as those queries.
_VARIANTS_PAGE_GQL = """
query ($id: ID!, $first: Int!, $after: String) {
  product(id: $id) {
    variants(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges {
        node {
          id title price availableForSale
          selectedOptions { name value }
          image { url }
        }
      }
    }
  }
}
"""

_VARIANTS_PAGE_SIZE = 250  # Shopify connection max


# ══════════════════════════════════════════════════════════════
# Helpers (mirror shopify_products.py exactly)
# ══════════════════════════════════════════════════════════════

def _slugify(s: str) -> str:
    """
    Slug normalisation. MUST stay byte-identical to
    store_loader/shopify_fetcher._slugify and
    api_builder/shopify_executor._slugify.

    Why it matters here: shopify_fetcher bakes _slugify(option value) into
    term["slug"], lookup_builder copies that into term.key, and the classifier
    puts term.key into the filter conditions. So filter terms are ALWAYS slugs.
    The variant data coming back from GraphQL carries raw display values. The
    only way the two can be compared is to run the raw value through the same
    function that produced the slug — see the "option" branch of _evaluate().

    If this ever diverges from the fetcher's version, every attribute filter
    silently stops matching, and the catalog must be re-fetched to repair it
    (slugs are baked in at fetch time, not computed on read).
    """
    return (
        (s or "")
        .strip()
        .lower()
        .replace("'", "")
        .replace('"', "")
        .replace("/", "-")
        .replace(" ", "-")
    )


def _gql(query, variables, token, domain):
    resp = http_requests.post(
        f"https://{domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
        json={"query": query, "variables": variables},
        headers={
            "Content-Type":           "application/json",
            "X-Shopify-Access-Token": token,
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        raise ValueError(f"Shopify GraphQL errors: {data['errors']}")
    return data


def _complete_variants(node: dict, token: str, domain: str) -> dict:
    """
    Drain the rest of a product's variants when the embedded first page was
    not all of them, appending to node["variants"]["edges"] in place.

    The product queries embed variants(first: 100). A product with more
    (Allspice: colours x finishes x sizes) silently lost everything past the
    100th, so a colour the catalog knew about (option values are complete)
    matched no fetched variant and the chat answered "no variation satisfies
    ['color']" for a variant that exists. Products with <= 100 variants cost
    nothing extra — hasNextPage is false and no request is made.
    """
    conn = node.get("variants") or {}
    page_info = conn.get("pageInfo") or {}
    if not page_info.get("hasNextPage"):
        return node

    edges = list(conn.get("edges") or [])
    cursor = page_info.get("endCursor")
    pages = 0
    while cursor:
        data = _gql(
            _VARIANTS_PAGE_GQL,
            {"id": node["id"], "first": _VARIANTS_PAGE_SIZE, "after": cursor},
            token, domain,
        )
        vconn = (((data.get("data") or {}).get("product") or {}).get("variants")) or {}
        new_edges = vconn.get("edges") or []
        edges.extend(new_edges)
        pages += 1
        vpi = vconn.get("pageInfo") or {}
        if not vpi.get("hasNextPage") or not new_edges:
            break
        cursor = vpi.get("endCursor")

    node["variants"] = {"edges": edges, "pageInfo": {"hasNextPage": False}}
    logger.info(
        f"[ShopifyGQL] variants paged | product={node.get('id')} "
        f"title={node.get('title')!r} total={len(edges)} extra_pages={pages}"
    )
    return node


def _normalize(node: dict) -> dict:
    """Shopify GraphQL product node → clean dict (same shape as shopify_products.py)."""
    return {
        "id":      node["id"],
        "title":   node["title"],
        "handle":  node["handle"],
        "tags":    node.get("tags", []),
        "status":  node.get("status", ""),
        "images": [
            {"url": e["node"]["url"], "alt": e["node"].get("altText", "")}
            for e in node.get("images", {}).get("edges", [])
        ],
        "collections": [
            {"id": e["node"]["id"], "handle": e["node"]["handle"], "title": e["node"]["title"]}
            for e in node.get("collections", {}).get("edges", [])
        ],
        "variants": [
            {
                "id":               e["node"]["id"],
                "title":            e["node"]["title"],
                "price":            e["node"]["price"],
                "availableForSale": e["node"]["availableForSale"],
                "selectedOptions":  e["node"]["selectedOptions"],
                "image":            (e["node"].get("image") or {}).get("url", ""),
            }
            for e in node.get("variants", {}).get("edges", [])
        ],
    }


def _to_gid(collection_id: str) -> str:
    s = str(collection_id)
    return s if s.startswith("gid://") else f"gid://shopify/Collection/{s}"


def _fetch_products(tag_query: str, token: str, domain: str, max_fetch: int = _MAX_FETCH) -> list:
    products, cursor = [], None
    while len(products) < max_fetch:
        batch = min(_BATCH_SIZE, max_fetch - len(products))
        data  = _gql(_PRODUCTS_GQL, {"query": tag_query, "first": batch, "after": cursor}, token, domain)
        pdata = data["data"]["products"]
        for edge in pdata.get("edges", []):
            products.append(_normalize(_complete_variants(edge["node"], token, domain)))
        pi = pdata.get("pageInfo", {})
        if not pi.get("hasNextPage") or not pdata.get("edges"):
            break
        cursor = pi["endCursor"]
    return products

def _fetch_from_collection(collection_id: str, tag_query: str, token: str, domain: str,
                            max_fetch: int = _MAX_FETCH) -> list:
    products, cursor = [], None
    gid = _to_gid(collection_id)
    while len(products) < max_fetch:
        batch = min(_BATCH_SIZE, max_fetch - len(products))
        data  = _gql(_COLLECTION_GQL,
                     {"collectionId": gid, "first": batch, "after": cursor},
                     token, domain)
        cdata = (data.get("data") or {}).get("collection")
        if not cdata:
            logger.warning(f"ShopifyGraphQLExecutor: collection {gid} not found or empty")
            break
        pdata = cdata.get("products", {})
        for edge in pdata.get("edges", []):
            products.append(_normalize(_complete_variants(edge["node"], token, domain)))
        pi = pdata.get("pageInfo", {})
        if not pi.get("hasNextPage") or not pdata.get("edges"):
            break
        cursor = pi["endCursor"]
    return products


def _loader_product_to_gql_shape(p: dict) -> dict:
    """StoreLoader (Woo-shaped) product → the _normalize() GraphQL shape.

    Lets the Layer-2 post-filter and _to_woo_shape run unchanged over the
    in-memory catalog when a query has no native Layer-1 narrowing (no tag
    query, no collection). The loader holds the ENTIRE catalog (fully drained
    at boot by shopify_fetcher), so this path has no _MAX_FETCH ceiling.

    Loader products carry a synthetic numeric ``id`` with the GID in
    ``_shopify_gid``; the GraphQL shape (and everything downstream, including
    GID-sniffing) expects the GID as ``id``, so map it here. Variation dicts
    already use GIDs as ``id``.
    """
    return {
        "id":     p.get("_shopify_gid") or p.get("id"),
        "title":  p.get("name", ""),
        "handle": p.get("slug", ""),
        "tags":   [t.get("name", "") for t in (p.get("tags") or []) if isinstance(t, dict)],
        "status": (p.get("status") or "active").upper(),
        "images": [
            {"url": img.get("src", ""), "alt": img.get("alt", "")}
            for img in (p.get("images") or []) if isinstance(img, dict)
        ],
        "collections": [
            {"id": c.get("id"), "handle": c.get("slug", ""), "title": c.get("name", "")}
            for c in (p.get("categories") or []) if isinstance(c, dict)
        ],
        "variants": [
            {
                "id":               v.get("_shopify_gid") or v.get("id"),
                "title":            "",
                "price":            v.get("price", ""),
                "availableForSale": bool(v.get("in_stock")),
                "selectedOptions": [
                    {"name": a.get("name", ""), "value": a.get("option", "")}
                    for a in (v.get("attributes") or []) if isinstance(a, dict)
                ],
            }
            for v in (p.get("variations") or []) if isinstance(v, dict)
        ],
    }


def _deduplicate(product_lists: list) -> list:
    seen = {}
    for products in product_lists:
        for p in products:
            seen[p["id"]] = p
    return list(seen.values())


# ══════════════════════════════════════════════════════════════
# Body → filter tree translation
# ══════════════════════════════════════════════════════════════

def _build_shopify_filter_tree(conditions: list) -> dict:
    """
    Recursively convert filter_builder conditions into the shopify_products.py
    filter tree shape that _evaluate() understands.

    filter_builder condition shapes:
        {"taxonomy": "product_tag",  "terms": ["slug1"], "operator": "IN"}
        {"taxonomy": "product_cat",  "terms": ["slug1"], "operator": "IN"}
        {"taxonomy": "finish",       "terms": ["honed"], "operator": "IN"}
        {"relation": "OR",  "conditions": [...]}   ← OR group
        {"field_type": "price", ...}               ← handled outside filters
        {"field_type": "stock_status", ...}        ← handled outside filters

    Target shapes for _evaluate():
        {"type": "tag",        "values": [...], "relation": "OR"}
        {"type": "collection", "values": [...], "relation": "OR"}
        {"type": "option",     "key": "finish", "values": [...], "relation": "OR"}
        {"type": "price",      "min": N, "max": N}
        {"type": "available",  "value": True}
        {"relation": "AND"|"OR", "conditions": [...]}   ← group
    """
    if not conditions:
        return {}

    converted = [_convert_condition(c) for c in conditions]
    converted = [c for c in converted if c]  # drop None (field_type nodes)

    if not converted:
        return {}
    if len(converted) == 1:
        return converted[0]
    return {"relation": "AND", "conditions": converted}


def _convert_condition(c: dict) -> Optional[dict]:
    """Convert a single filter_builder condition node to _evaluate() shape."""
    # ── group node ──
    if "relation" in c and "conditions" in c:
        rel = c["relation"].upper()
        subs = [_convert_condition(sub) for sub in c["conditions"]]
        subs = [s for s in subs if s]
        if not subs:
            return None
        if len(subs) == 1:
            return subs[0]
        return {"relation": rel, "conditions": subs}

    # ── field_type nodes (price / stock) — handled at body level, skip here ──
    if c.get("field_type"):
        return None

    taxonomy = c.get("taxonomy", "")
    terms    = c.get("terms") or []
    operator = c.get("operator", "IN").upper()

    if not terms:
        return None

    # NOT IN → same typed node with negate=True. _evaluate() inverts the
    # membership result; _build_tag_query / _extract_collections /
    # _collection_relation all skip negated nodes so exclusions are enforced
    # ONLY in the Python post-filter (never at the Shopify fetch layer).
    # Previously these conditions were silently dropped, so refinement
    # exclusions ("not glossy") returned wrong results without any error.
    negate = (operator == "NOT IN")

    inner_rel = "OR"  # filter_builder IN conditions are always OR within the term list

    # ── tag ──
    if taxonomy == "product_tag":
        node = {"type": "tag", "values": terms, "relation": inner_rel}
    # ── collection ──
    elif taxonomy == "product_cat":
        node = {"type": "collection", "values": terms, "relation": inner_rel}
    # ── variant option (everything else) ──
    # taxonomy is the attribute key, e.g. "finish", "size", "pa_color" → strip pa_
    else:
        attr_key = taxonomy.removeprefix("pa_")
        node = {
            "type": "option",
            # Carry the slug itself, not a display name rebuilt from it.
            # The old code did .replace("-", " ").title() to reconstruct
            # "Tile Size" from "tile-size", which round-trips fine for simple
            # names but not for any option whose name contained punctuation:
            # "Chip/Tile Size" slugs to "chip-tile-size" and rebuilds as
            # "Chip Tile Size", which never matches. _evaluate() now slugifies
            # the Shopify option name instead, so the comparison is symmetric.
            "key": attr_key,
            "name": attr_key.replace("-", " ").title(),  # kept for logging/debug
            "values": terms,
            "relation": inner_rel,
        }

    if negate:
        node["negate"] = True
    # Original taxonomy (product_tag / product_cat / pa_finish …), kept so the
    # OR-group breakdown can report branches in the same shape the Woo plugin
    # returns. _evaluate() and the Layer 1 helpers ignore it.
    node["taxonomy"] = taxonomy
    return node


# ══════════════════════════════════════════════════════════════
# Layer 1 helpers  (ported from shopify_products.py verbatim)
# ══════════════════════════════════════════════════════════════

def _build_tag_query(node: dict) -> Optional[str]:
    if "type" in node:
        if node["type"] != "tag":
            return None
        if node.get("negate"):
            return None   # exclusions are enforced in the Python post-filter only
        values = node.get("values", [])
        if not values:
            return None
        rel   = node.get("relation", "OR").upper()
        parts = [f"tag:{v}" for v in values]
        return parts[0] if len(parts) == 1 else f"({f' {rel} '.join(parts)})"

    if "conditions" in node:
        rel   = node.get("relation", "AND").upper()
        parts = [_build_tag_query(c) for c in node["conditions"]]
        parts = [p for p in parts if p]
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else f"({f' {rel} '.join(parts)})"

    return None


def _has_mixed_or(node: dict) -> bool:
    if "type" in node:
        return False
    if "conditions" in node:
        if node.get("relation", "AND").upper() == "OR":
            types = {c["type"] for c in node["conditions"] if "type" in c}
            if "tag" in types and types & {"option", "price", "available"}:
                return True
        return any(_has_mixed_or(c) for c in node.get("conditions", []))
    return False


def _extract_collections(node: dict) -> list:
    found = []
    if "type" in node:
        if node["type"] == "collection" and not node.get("negate"):
            found.extend(node.get("values", []))
        return found
    for c in node.get("conditions", []):
        found.extend(_extract_collections(c))
    return found


def _collection_in_or(node: dict) -> bool:
    """True when a positive collection sits in an OR group beside something
    else ("in Mosaics OR tagged mosaic-look"). Fetching only that collection
    would never see products that match the other branch, so the caller
    fetches the whole catalog and checks membership in Layer 2 instead."""
    if "type" in node:
        return False
    conditions = node.get("conditions", [])
    if node.get("relation", "AND").upper() == "OR":
        has_coll = any(c.get("type") == "collection" and not c.get("negate") for c in conditions)
        has_other = any(c.get("type") != "collection" for c in conditions)
        if has_coll and has_other:
            return True
    return any(_collection_in_or(c) for c in conditions)


def _enforce_collections(node: dict) -> None:
    """Mark every positive collection node so _evaluate checks membership."""
    if "type" in node:
        if node["type"] == "collection" and not node.get("negate"):
            node["enforce"] = True
        return
    for c in node.get("conditions", []):
        _enforce_collections(c)


def _collection_relation(node: dict) -> Optional[str]:
    if "type" in node:
        return None
    conditions = node.get("conditions", [])
    if any(c.get("type") == "collection" and not c.get("negate") for c in conditions):
        return node.get("relation", "AND").upper()
    for c in conditions:
        r = _collection_relation(c)
        if r:
            return r
    return None


# ══════════════════════════════════════════════════════════════
# Layer 2 — Python post-filter  (ported from shopify_products.py verbatim)
# ══════════════════════════════════════════════════════════════

def _norm_label(s: str) -> str:
    """Tag/collection name normalisation used by _evaluate (and by
    shopify_search_diag, which must match tags exactly the way Layer 2 does)."""
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def _evaluate(node: dict, product: dict, variant: dict) -> bool:
    if "type" in node:
        t      = node["type"]
        negate = bool(node.get("negate"))

        def _norm(s: str) -> str:
            # Normalise both sides so a filter slug matches Shopify's raw
            # name: every run of non-alphanumerics becomes one hyphen.
            # "glossy-finish" == "Glossy Finish", and "7-16-thick" ==
            # '7/16" Thick'. The old version only mapped "-"/"_" to spaces,
            # so any tag or collection with a slash, quote or dot in its
            # name ('7/16" Thick') never matched here — Shopify's own tag
            # search found the products in Layer 1 and Layer 2 dropped them
            # all, giving zero results.
            return _norm_label(s)

        if t == "tag":
            rel          = node.get("relation", "OR").upper()
            product_tags = {_norm(tag) for tag in product.get("tags", [])}
            matches      = [_norm(v) in product_tags for v in node.get("values", [])]
            result       = any(matches) if rel == "OR" else all(matches)

        elif t == "collection":
            if not negate and not node.get("enforce"):
                result = True  # positive filter enforced at fetch level
            else:
                # Negated, or a collection inside an OR (see
                # _collection_in_or): membership is checked here.
                # Negated collections are NOT enforced at fetch (see
                # _extract_collections), so membership must be evaluated here.
                # result = "is a member"; the shared inversion below turns it
                # into the exclusion.
                wanted = {_norm(v) for v in node.get("values", [])}
                have   = set()
                for c in product.get("collections", []):
                    have.add(_norm(c.get("handle", "")))
                    have.add(_norm(c.get("title", "")))
                result = bool(wanted & have)

        elif t == "option":
            # No `relation` handling: a variant holds exactly one value per
            # option, so a multi-value option filter is inherently OR, which is
            # what the membership test below does. (The pre-existing code read
            # node["relation"] here and never used it.)
            # Both sides are slugified so a filter term like "12x24" can match
            # the raw Shopify option value '12"x24"'.
            #
            # This branch previously compared node["values"] (slugs, straight
            # from term.key) against selectedOptions[].value (raw display
            # strings) with nothing but .lower(). Single-word values such as
            # "Honed" or "Matte" happen to be identical in both forms, so
            # finish and colour filters worked and hid the bug — but every
            # size value carries quotes, dots, slashes or parentheses that
            # slugification rewrites, so no size filter could ever match.
            # Note the sibling "tag" and "collection" branches above already
            # bridge the two forms via _norm(); this one was simply missed.
            # _norm() alone would not be enough here: it maps hyphens to
            # spaces but leaves quotes and dots untouched.
            opt_key = node.get("key") or _slugify(node.get("name", ""))
            opt_vals = {_slugify(v) for v in node.get("values", [])}
            var_opts = {
                _slugify(o.get("name", "")): _slugify(o.get("value", ""))
                for o in variant.get("selectedOptions", [])
            }
            var_val = var_opts.get(opt_key)
            result = var_val in opt_vals if var_val is not None else False

        elif t == "price":
            price  = float(variant.get("price", 0))
            result = True
            if "min" in node and price < float(node["min"]):
                result = False
            if "max" in node and price > float(node["max"]):
                result = False

        elif t == "available":
            result = variant.get("availableForSale", False) == node.get("value", True)

        else:
            result = True

        return (not result) if negate else result

    if "conditions" in node:
        rel = node.get("relation", "AND").upper()
        if rel == "OR":
            return any(_evaluate(c, product, variant) for c in node["conditions"])
        return all(_evaluate(c, product, variant) for c in node["conditions"])

    return True


def _post_filter(raw_products: list, filter_tree: dict,
                 search_f: str, price_f: dict, stock_f: str) -> list:
    """
    Apply Layer 2 filtering to raw GraphQL products.
    Returns products with only matching variants retained.
    """
    results = []
    for product in raw_products:

        # ── free-text ──
        if search_f:
            tag_text = " ".join(
                t.lower() for t in product.get("tags", [])
            )
            variation_text = " ".join(
                o["value"].lower()
                for v in product.get("variants", [])
                for o in v.get("selectedOptions", [])
            )
            haystack = " ".join(filter(None, [
                product.get("title", "").lower(),
                tag_text,
                variation_text,
            ]))
            if search_f not in haystack:
                continue

        # ── per-variant filter ──
        matching_variants = []
        for variant in product.get("variants", []):
            # price
            if price_f:
                price = float(variant.get("price", 0))
                mn, mx = price_f.get("min"), price_f.get("max")
                if mn is not None and price < float(mn):
                    continue
                if mx is not None and price > float(mx):
                    continue
            # stock
            if stock_f:
                avail = variant.get("availableForSale", False)
                if stock_f == "instock" and not avail:
                    continue
                if stock_f == "outofstock" and avail:
                    continue
            # filter tree (tags, options, collections)
            if filter_tree and not _evaluate(filter_tree, product, variant):
                continue
            matching_variants.append(variant)

        if matching_variants:
            results.append({**product, "variants": matching_variants})

    return results


# ══════════════════════════════════════════════════════════════
# OR-group breakdown  (mirrors the Woo plugin's or_group_breakdown)
# ══════════════════════════════════════════════════════════════
#
# The Woo plugin (class-api.php) returns, for every OR group whose branches
# span more than one taxonomy, a per-branch count:
#     [[{"taxonomy", "terms", "role", "count", "by_term"?}, ...], ...]
# response_generator uses it to name the OR group in the bot message
# ("**Pavers** (Tag: 1 • Category: 4)"). Without it, an OR pair such as
# "pavers (tag OR collection)" was silently left out of the message on
# Shopify stores. Same shape here, so chat.py / response_generator need no
# platform-specific code.

def _branch_role(taxonomy: str) -> str:
    if taxonomy == "product_cat":
        return "category"
    if taxonomy == "product_tag":
        return "tag"
    return "attribute"


def _node_taxonomy(node: dict) -> str:
    if node.get("taxonomy"):
        return node["taxonomy"]
    t = node.get("type")
    if t == "tag":
        return "product_tag"
    if t == "collection":
        return "product_cat"
    return "pa_" + (node.get("key") or "")


def _find_or_groups(node: dict, path: tuple = ()) -> list:
    """(path, group) for every OR group whose children are all plain leaves —
    the same "flat cross-taxonomy OR" shape the plugin's find_or_groups_php
    looks for. `path` is the chain of child indexes from the root."""
    if not isinstance(node, dict) or "type" in node:
        return []
    found = []
    conditions = node.get("conditions", [])
    if (node.get("relation", "AND").upper() == "OR" and conditions
            and all("type" in c for c in conditions)):
        found.append((path, node))
    for i, c in enumerate(conditions):
        found.extend(_find_or_groups(c, path + (i,)))
    return found


def _replace_at(node: dict, path: tuple, replacement: dict) -> dict:
    """Copy of `node` with the sub-node at `path` swapped for `replacement`."""
    if not path:
        return replacement
    conditions = list(node.get("conditions", []))
    conditions[path[0]] = _replace_at(conditions[path[0]], path[1:], replacement)
    return {**node, "conditions": conditions}


def _build_or_group_breakdown(raw_products: list, filter_tree: dict,
                              search_f: str, price_f: dict, stock_f: str) -> list:
    """Per-branch product counts for each cross-taxonomy OR group, with every
    other filter still applied. `raw_products` must be the Layer 1 set the
    full query was filtered from — it is always a superset of every branch
    (an OR group with a collection or a mixed tag/option OR is fetched from
    the whole catalog, see execute_from_body)."""
    breakdown = []
    if not filter_tree:
        return breakdown

    def _count(tree: dict) -> int:
        return len(_post_filter(raw_products, tree, search_f, price_f, stock_f))

    for path, group in _find_or_groups(filter_tree):
        leaves = group["conditions"]
        if len({_node_taxonomy(leaf) for leaf in leaves}) < 2:
            continue  # same-taxonomy OR — nothing to break down (same as plugin)

        branches = []
        for leaf in leaves:
            taxonomy = _node_taxonomy(leaf)
            terms = list(leaf.get("values", []))
            branch = {
                "taxonomy": taxonomy,
                "terms":    terms,
                "role":     _branch_role(taxonomy),
                "count":    _count(_replace_at(filter_tree, path, leaf)),
            }
            if len(terms) > 1:
                branch["by_term"] = {
                    term: _count(_replace_at(filter_tree, path, {**leaf, "values": [term]}))
                    for term in terms
                }
            branches.append(branch)
        breakdown.append(branches)

    return breakdown


# ══════════════════════════════════════════════════════════════
# Result normalisation  (GraphQL → Woo-shaped dicts chat.py expects)
# ══════════════════════════════════════════════════════════════

def _to_woo_shape(gql_product: dict, link_base: str) -> dict:
    """
    Convert a _normalize()-shaped GraphQL product into the Woo-shaped dict
    that format_product() / format_variation() in formatters.py expects.

    Mirrors shopify_fetcher._normalise_product() but works on the lighter
    GraphQL node (no descriptionHtml, no priceRangeV2, etc.).
    """
    variants = gql_product.get("variants", [])
    images   = gql_product.get("images", [])

    variation_dicts = []
    for v in variants:
        variation_dicts.append({
            "id":            v["id"],
            "price":         v.get("price", ""),
            "regular_price": v.get("price", ""),
            "sale_price":    "",
            "in_stock":      v.get("availableForSale", False),
            "stock_status":  "instock" if v.get("availableForSale") else "outofstock",
            "attributes": [
                {"name": o["name"], "option": o["value"]}
                for o in v.get("selectedOptions", [])
            ],
            # Matches the object shape shopify_fetcher._normalise_product() and
            # WooCommerce's own REST API use ({id, src, alt}) — formatters.py's
            # variation_image_urls() reads raw["image"]["src"], and every other
            # producer of a "Woo-shaped" variation already sends it this way.
            "image":         {"src": v.get("image", "")} if v.get("image") else {},
            "_shopify_gid": v["id"],
        })

    any_in_stock = any(v.get("availableForSale", False) for v in variants)
    min_price    = min((v.get("price", "0") for v in variants), default="0",
                       key=lambda p: float(p or 0))

    return {
        "id":            gql_product["id"],   # Shopify GID string
        "_shopify_gid":  gql_product["id"],
        "name":          gql_product["title"],
        "slug":          gql_product["handle"],
        "type":          "variable" if len(variants) > 1 else "simple",
        "status":        gql_product.get("status", "active").lower(),
        "description":   "",
        "short_description": "",
        "price":         min_price,
        "regular_price": min_price,
        "sale_price":    "",
        "in_stock":      any_in_stock,
        "stock_status":  "instock" if any_in_stock else "outofstock",
        # link_base: the store's primary domain (StoreLoader.storefront_base()).
        "permalink":     f"{link_base}/products/{gql_product['handle']}",
        "categories": [
            {"id": i + 1, "name": c["title"], "slug": c["handle"]}
            for i, c in enumerate(
                c for c in gql_product.get("collections", [])
                if not is_hidden_collection(c.get("handle"))  # Home page (shopify_fetcher)
            )
        ],
        "tags": [
            {"id": i + 1, "name": t, "slug": t.lower().replace(" ", "-")}
            for i, t in enumerate(gql_product.get("tags", []))
        ],
        "attributes":  [],     # not returned; variant options are in variations
        "variations":  variation_dicts,
        "images": [
            {"id": i + 1, "src": img.get("url", ""), "alt": img.get("alt", "")}
            for i, img in enumerate(images)
        ],
        "related_ids": [],
    }


# ══════════════════════════════════════════════════════════════
# Executor
# ══════════════════════════════════════════════════════════════

class ShopifyGraphQLExecutor:
    """
    Drop-in replacement for ShopifyQueryExecutor.

    Accepts the same execute_from_body(body) interface and returns the
    identical response shape:

        {
            "products": [woo-shaped dicts],
            "page":     int,
            "per_page": int,
            "total":    int,
            "pages":    int,
            "_raw":     dict,
        }

    Usage in chat.py (_execute_api_calls):

        executor = ShopifyGraphQLExecutor(get_store_loader())
        result   = executor.execute_from_body(call.body)
    """

    def __init__(self, store_loader):
        self._loader = store_loader

    # ── public ───────────────────────────────────────────────

    def execute_from_body(self, body: dict) -> dict:
        import time
        t0       = time.time()
        page     = body.get("page", 1)
        per_page = body.get("per_page", 4)

        logger.info(
            f"[ShopifyGQL] execute_from_body | page={page} per_page={per_page} "
            f"search={body.get('search')!r} stock={body.get('stock_status')!r} "
            f"price={body.get('price')} ids={body.get('ids')}"
        )

        token = self._get_token()
        domain = self._loader.shopify_domain

        # ── product_id fast-path ─────────────────────────────
        ids = body.get("ids")
        if ids:
            logger.info(f"[ShopifyGQL] fast-path: fetching by ids={ids}")
            result = self._fetch_by_ids(ids, page, per_page, token, domain)
            logger.info(
                f"[ShopifyGQL] fast-path done | found={result['total']} "
                f"elapsed={round(time.time()-t0,2)}s"
            )
            return result

        # ── translate body → filter tree ─────────────────────
        raw_conditions = (body.get("filters") or {}).get("conditions") or []
        filter_tree    = _build_shopify_filter_tree(raw_conditions)

        logger.debug(f"[ShopifyGQL] filter_tree={filter_tree}")

        search_f = (body.get("search") or "").lower().strip()
        price_f  = body.get("price") or {}
        stock_f  = body.get("stock_status") or ""

        # ── Layer 1: Shopify native fetch ─────────────────────
        mixed_or = _has_mixed_or(filter_tree)
        if mixed_or:
            tag_query = ""
            logger.info("[ShopifyGQL] Layer1: mixed OR detected — skipping tag pre-filter")
        else:
            tag_query = _build_tag_query(filter_tree) or ""
            if tag_query:
                logger.info(f"[ShopifyGQL] Layer1: tag_query={tag_query!r}")

        collections = _extract_collections(filter_tree)
        logger.info(
            f"[ShopifyGQL] Layer1: collections={collections} "
            f"tag_query={tag_query!r}"
        )

        if collections and _collection_in_or(filter_tree):
            # "collection OR tag": a collection fetch would miss every product
            # that only matches the other branch. Use the whole in-memory
            # catalog and let Layer 2 check collection membership.
            _enforce_collections(filter_tree)
            loader_products = getattr(self._loader, "products", None) if self._loader else None
            if loader_products:
                logger.info(
                    f"[ShopifyGQL] Layer1: collection inside an OR — using in-memory "
                    f"catalog ({len(loader_products)} products), membership checked in Layer2"
                )
                raw = [_loader_product_to_gql_shape(p) for p in loader_products]
                layer1_source = "memory:catalog(collection-in-OR)"
            else:
                logger.info("[ShopifyGQL] Layer1: collection inside an OR — querying full catalog")
                raw = _fetch_products("", token, domain)
                layer1_source = "live:full-catalog(collection-in-OR)"

        elif not collections:
            loader_products = getattr(self._loader, "products", None) if self._loader else None
            if not tag_query and loader_products:
                # No native narrowing at all → a live fetch would be a
                # full-catalog scan truncated at _MAX_FETCH (250). The loader
                # already holds the COMPLETE catalog in memory (refreshed by
                # RefreshScheduler), so filter that instead: no ceiling, no
                # API cost. Freshness is bounded by the loader refresh cycle;
                # tag/collection-narrowed queries below remain fully live.
                logger.info(
                    f"[ShopifyGQL] Layer1: no native narrowing — using in-memory "
                    f"catalog ({len(loader_products)} products, no fetch cap)"
                )
                raw = [_loader_product_to_gql_shape(p) for p in loader_products]
                layer1_source = "memory:catalog(no-narrowing)"
            else:
                logger.info("[ShopifyGQL] Layer1: no collection filter — querying full catalog")
                raw = _fetch_products(tag_query, token, domain)
                layer1_source = f"live:products-search({tag_query or 'all'})"

        elif len(collections) == 1:
            gid = self._slug_to_gid(collections[0])
            logger.info(f"[ShopifyGQL] Layer1: single collection slug={collections[0]!r} gid={gid!r}")
            raw = _fetch_from_collection(gid, tag_query, token, domain)
            layer1_source = f"live:collection({collections[0]})"

        else:
            col_rel = _collection_relation(filter_tree) or "AND"
            logger.info(
                f"[ShopifyGQL] Layer1: multi-collection count={len(collections)} "
                f"relation={col_rel}"
            )
            if col_rel == "OR":
                # domain and token are resolved ONCE above, in this calling
                # thread, and passed explicitly into every worker — the same
                # reasoning as woo_client.execute_all()'s thread pool: a
                # worker calling get_store_loader() itself would see no
                # request context and get None, and the wrong-tenant-data
                # risk from resolving it some other way is worse than that.
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(len(collections), 5)
                ) as pool:
                    futures = [
                        pool.submit(_fetch_from_collection,
                                    self._slug_to_gid(col), tag_query, token, domain)
                        for col in collections
                    ]
                    raw = _deduplicate(
                        [f.result() for f in concurrent.futures.as_completed(futures)]
                    )
                logger.info(f"[ShopifyGQL] Layer1: parallel fetch + dedup → {len(raw)} products")
                layer1_source = f"live:collections-OR({','.join(collections)})"
            else:
                gid = self._slug_to_gid(collections[0])
                logger.info(
                    f"[ShopifyGQL] Layer1: AND collections — fetching first "
                    f"slug={collections[0]!r} gid={gid!r}, post-filter enforces rest"
                )
                raw = _fetch_from_collection(gid, tag_query, token, domain)
                layer1_source = f"live:collection({collections[0]})+AND-post-filter"
                # Only the first collection was enforced by the fetch. Without
                # this, _evaluate treated every other positive collection as
                # already satisfied, so "Exterior Floor AND Mosaics" returned
                # every Exterior Floor product.
                _enforce_collections(filter_tree)

        logger.info(f"[ShopifyGQL] Layer1 done | raw_products={len(raw)}")

        # ── Layer 2: Python post-filter ───────────────────────
        filtered = _post_filter(raw, filter_tree, search_f, price_f, stock_f)
        logger.info(
            f"[ShopifyGQL] Layer2 done | after_filter={len(filtered)} "
            f"(dropped {len(raw)-len(filtered)})"
        )

        # ── Opt-in diagnostics (SHOPIFY_SEARCH_DIAG=1) ────────
        # Read-only evidence for count mismatches against Shopify; never
        # changes the result, and its own failure never fails the search.
        if shopify_search_diag.enabled():
            try:
                shopify_search_diag.run(
                    raw=raw, filtered=filtered, filter_tree=filter_tree,
                    search_f=search_f, price_f=price_f, stock_f=stock_f,
                    token=token, domain=domain, layer1_source=layer1_source,
                )
            except Exception as exc:
                logger.warning(f"[ShopifyDiag] diagnostics failed — search unaffected: {exc}")

        # ── OR-group breakdown (for the bot message) ──────────
        or_group_breakdown = []
        try:
            or_group_breakdown = _build_or_group_breakdown(
                raw, filter_tree, search_f, price_f, stock_f
            )
            if or_group_breakdown:
                logger.info(f"[ShopifyGQL] or_group_breakdown={or_group_breakdown}")
        except Exception as exc:  # message detail only — never fail the search
            logger.warning(f"[ShopifyGQL] or_group_breakdown failed: {exc}")

        # ── Convert to Woo-shaped dicts ───────────────────────
        woo_products = [_to_woo_shape(p, self._link_base()) for p in filtered]

        # ── Paginate ──────────────────────────────────────────
        total  = len(woo_products)
        pages  = max(1, -(-total // per_page)) if total else 0
        start  = (page - 1) * per_page
        sliced = woo_products[start: start + per_page]
        self._attach_loader_details(sliced)

        logger.info(
            f"[ShopifyGQL] result | total={total} pages={pages} "
            f"page={page} returning={len(sliced)} "
            f"elapsed={round(time.time()-t0,2)}s"
        )

        return {
            "products": sliced,
            "page":     page,
            "per_page": per_page,
            "total":    total,
            "pages":    pages,
            "_raw":     {"products": sliced},
            "or_group_breakdown": or_group_breakdown,
        }

    # ── private ──────────────────────────────────────────────

    def _get_token(self) -> str:
        token_row = ShopifyToken.query.get(self._loader.shopify_domain)
        if not token_row or token_row.is_expired:
            raise RuntimeError("Shopify Admin token missing or expired")
        return token_row.access_token

    def _attach_loader_details(self, woo_products: list) -> list:
        """Fill description/short_description from the store-loader copy.

        The live GraphQL queries deliberately omit descriptionHtml (kept light
        for search), so _to_woo_shape leaves them empty. The loader's bulk
        fetch DOES load descriptions — join them in for the returned page so
        product-detail answers aren't blank. In-place; returns the list.
        """
        loader_products = getattr(self._loader, "products", None) if self._loader else None
        if not (woo_products and loader_products):
            return woo_products
        by_gid = {
            p.get("_shopify_gid"): p
            for p in loader_products if p.get("_shopify_gid")
        }
        for wp in woo_products:
            src = by_gid.get(wp.get("_shopify_gid") or wp.get("id"))
            if not src:
                continue
            if not wp.get("description"):
                wp["description"] = src.get("description", "")
            if not wp.get("short_description"):
                wp["short_description"] = src.get("short_description", "")
        return woo_products

    def _slug_to_gid(self, slug: str) -> str:
        """
        Map a collection slug to its Shopify GID using the raw categories list.

        lookup_builder builds category_by_key as CatalogCategory objects and
        drops _shopify_gid, so we walk store_loader.categories (the raw list
        from shopify_fetcher._normalise_collection) which still carries it.
        """
        for cat in (self._loader.categories or []):
            if cat.get("slug") == slug:
                gid = cat.get("_shopify_gid")
                if gid:
                    return gid
        # Fallback: treat slug as numeric id or pass-through GID
        logger.warning(f"ShopifyGraphQLExecutor: no GID found for slug '{slug}', using slug as-is")
        return _to_gid(slug)

    def _link_base(self) -> str:
        """Product links: the primary domain, else the install domain."""
        base = getattr(self._loader, "storefront_base", None)
        if callable(base):
            return base()
        return f"https://{self._loader.shopify_domain}"

    def _fetch_by_ids(self, ids: list, page: int, per_page: int, token: str, domain: str) -> dict:
        """
        Fetch specific products by Shopify GID or synthetic numeric id.
        Resolves numeric ids → GIDs via store_loader.categories raw list.
        """
        gids = []
        id_set = {str(i) for i in ids}
        for p in (self._loader.products or []):
            if (str(p.get("id", "")) in id_set
                    or str(p.get("_shopify_gid", "")) in id_set):
                gid = p.get("_shopify_gid")
                if gid:
                    gids.append(gid)

        if not gids:
            return {"products": [], "page": page, "per_page": per_page,
                    "total": 0, "pages": 0, "_raw": {}}

        # Build a tag query using the GID filter Shopify supports
        # Shopify doesn't support id: IN queries in the product query string,
        # so we fetch each product via a single-product products query using
        # "id:<numeric>" query syntax (strip gid:// prefix for query string).
        raw = []
        for gid in gids:
            numeric = gid.split("/")[-1]
            result  = _fetch_products(f"id:{numeric}", token, domain, max_fetch=1)
            raw.extend(result)

        woo_products = [_to_woo_shape(p, self._link_base()) for p in raw]
        total  = len(woo_products)
        pages  = max(1, -(-total // per_page)) if total else 0
        start  = (page - 1) * per_page
        sliced = woo_products[start: start + per_page]
        self._attach_loader_details(sliced)

        return {
            "products": sliced,
            "page":     page,
            "per_page": per_page,
            "total":    total,
            "pages":    pages,
            "_raw":     {"products": sliced},
        }