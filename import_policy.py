"""
import_policy.py — preview (and optionally build) the chat's copy of the
MiraQ Shopper privacy policy by hand.

You normally don't need this: on first use the backend builds
policy_search/privacy_policy.json from POLICY_SOURCE_FILE by itself when the
JSON is missing (policy_search/document.py). Use this to check how a new
version of the Word file reads BEFORE deleting the old JSON:

    python import_policy.py --dry-run                     # read POLICY_SOURCE_FILE, print, write nothing
    python import_policy.py path/to/policy.docx --dry-run # read another file
    python import_policy.py --url --dry-run               # read the published page instead
    python import_policy.py                               # build the JSON if it doesn't exist yet
    python import_policy.py --force                       # replace an existing JSON

Accepts .docx, .html/.htm or .txt/.md (see policy_search/source.py). It
refuses to write when the result looks wrong (no numbered sections, or a
section with no text). Restart the app after writing a new JSON.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

from policy_search.document import json_path, public_url
from policy_search.source import blocks_from_html, build_policy, check, load_source, summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Preview/build the chat's privacy policy copy.")
    ap.add_argument("source", nargs="?", help="policy file (default: POLICY_SOURCE_FILE from .env)")
    ap.add_argument("--url", nargs="?", const=True,
                    help="read the published page instead (optionally give its URL)")
    ap.add_argument("--out", default=None, help="JSON to write (default: the one the app reads)")
    ap.add_argument("--dry-run", action="store_true", help="print the result, write nothing")
    ap.add_argument("--force", action="store_true", help="replace an existing JSON")
    args = ap.parse_args(argv)

    if args.url:
        import requests
        page = public_url() if args.url is True else args.url
        resp = requests.get(page, timeout=30, headers={"User-Agent": "MiraQ-policy-import/1.0"})
        resp.raise_for_status()
        blocks, full = blocks_from_html(resp.text)
        policy = build_policy(blocks, full, public_url())
        source = page
    else:
        source = args.source or (os.getenv("POLICY_SOURCE_FILE") or "").strip()
        if not source:
            print("No policy file: pass one, or set POLICY_SOURCE_FILE in .env")
            return 2
        policy = load_source(source, public_url())

    print(f"source:        {source}")
    print(summary(policy))
    problems = check(policy)
    if problems:
        print("\nNOT USABLE — fix these first:", *problems, sep="\n  - ")
        return 1
    if args.dry_run:
        print("\n(dry run — nothing written)")
        return 0

    out = args.out or json_path()
    if os.path.exists(out) and not args.force:
        print(f"\n{out} already exists — left as it is. Delete it (or use --force) to replace it.")
        return 0
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out) or ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(policy, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, out)
    print(f"\nwritten: {out}\nRestart the app to use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
